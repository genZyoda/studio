"""mascot: a talking mascot for the seconds it is on screen, laid out as one track timed to the
finished video. Two modes (`--mascot-mode` or plan.mascot.mode):

  lipsync       (default) audio-driven 2D lip-sync: mouth cues from the program audio (Rhubarb Lip
                Sync), one drawn mouth per frame and a small loudness-driven head bob. Minutes of
                CPU for a whole video, no camera needed. See steps/lipsync.py.
  liveportrait  the speaker's own face drives the mascot (LivePortrait). Much richer motion, but
                minutes of GPU per ten seconds of video, and it needs the camera track.

Mascots live in folders under config.mascots_dir() (`--mascot <name>` or plan.mascot.name):

  <mascots>/<name>/mascot.json   {"image": "open.png", "still": "closed.png",
                                  "liveportrait": {...LivePortrait options...}}
  <mascots>/<name>/open.png      the mascot with its mouth OPEN (LivePortrait closes it to
                                 match the speaker; a closed-mouth source can't open)
  <mascots>/<name>/mouths/       lipsync's mouth drawings, made once from these and reused

How memory stays low (liveportrait):
- the camera is cut to the kept seconds first, at 15 fps and 360 px high;
- that is split into short chunks (20 s by default), named by their content, so a changed cut
  only re-animates the chunks that changed;
- ONE LivePortrait process loads the model once and works through the chunks one by one;
- PyTorch's GPU memory is capped with PYTORCH_MPS_HIGH_WATERMARK_RATIO.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

from .. import config, heavy, media, runner
from .. import lipsync as lipsync_rules
from ..lipsync import MODES
from ..media import cfr_chain as _cfr_chain
from ..media import seek_args as _seek_args
from ..timeline import QUANTUM, segments
from ..workdir import Work, file_fingerprint, read_json, write_json
from . import Step, register
from . import lipsync as lipsync_step
from .lipsync import run_lipsync

LP_WORKER = Path(__file__).resolve().parent.parent / "lp_worker.py"
DEFAULTS = {"fps": 15, "size": 512, "chunk_seconds": 20, "driving_height": 360}
LIPSYNC_DEFAULTS = {
    "fps": 30,
    "size": 512,
    # The mouth's look: one named style (lipsync.MOUTH_STYLES: current, mild, subtle, very-subtle),
    # and any lever on its own over it (None: the style's). See lipsync.MOUTH_LEVERS.
    "mouth_style": "current",
    "mouth_set": None,  # which drawings: "full" or "gentle" (opened far less)
    "mouth_range": None,  # "full", "no-wide" (never the widest mouth) or "small"
    "mouth_hold": None,  # frames a mouth stays before it may change
    "mouth_fade": None,  # frames of crossfade between mouths (0: hard cut)
    "bob_px": None,  # head lift at full voice, in track pixels (0 turns the bob off)
    "cue_seconds": 60,  # Rhubarb reads the audio in pieces of at most this long...
    "cue_jobs": 6,  # ...this many at a time
    "recognizer": "pocketSphinx",  # English, uses the transcript; "phonetic": any language, ~20x cheaper
}
LP_DEFAULTS = {
    "flag_crop_driving_video": True,
    "flag_normalize_lip": True,
    "driving_multiplier": 1.5,
    "flag_pasteback": True,
    "flag_do_crop": True,
    "flag_stitching": True,
    "flag_relative_motion": True,
}


def mascot_conf(plan: dict) -> dict:
    """plan.mascot as a dict: an object as written, `"none"` as {"name": None, "none": True}."""
    m = plan.get("mascot")
    if m == "none":
        return {"name": None, "none": True}
    return m if isinstance(m, dict) else {}


def mascot_name(w: Work) -> str | None:
    conf = mascot_conf(w.plan)
    if conf.get("none"):
        return None  # the plan says no mascot: the camera shows instead
    return os.environ.get("STUDIO_MASCOT") or conf.get("name")


def mascot_mode(w: Work) -> str:
    mode = os.environ.get("STUDIO_MASCOT_MODE") or mascot_conf(w.plan).get("mode") or "lipsync"
    if mode not in MODES:
        raise SystemExit(f"mascot mode {mode!r}: choose one of {', '.join(MODES)}")
    return mode


def mascot_enabled(w: Work) -> bool:
    """A mascot is named, and its mode can run here (liveportrait needs the camera track)."""
    if not mascot_name(w):
        return False
    return mascot_mode(w) == "lipsync" or bool(w.source.get("camera"))


def mascot_spec(name: str) -> tuple[Path, dict]:
    d = config.mascots_dir() / name
    f = d / "mascot.json"
    if not f.exists():
        raise SystemExit(f"mascot {name!r} not found: expected {f} (see `studio mascots`)")
    spec = read_json(f)
    return d, spec


MOUTH_KEYS = ("mouth_style", "mouth_set", "mouth_range", "mouth_hold", "mouth_fade", "bob_px")


def mouth_look(s: dict) -> dict:
    """The mouth's levers from the settings: the style, with any lever set on its own over it."""
    over = {"set": s["mouth_set"], "range": s["mouth_range"], "hold": s["mouth_hold"]}
    over |= {"fade": s["mouth_fade"], "bob": s["bob_px"]}
    try:
        return lipsync_rules.mouth_look(s["mouth_style"], over)
    except ValueError as e:
        raise SystemExit(f"mascot: {e}") from None


def _settings(w: Work) -> dict:
    mode = mascot_mode(w)
    base = LIPSYNC_DEFAULTS if mode == "lipsync" else DEFAULTS
    s = {**base, **{k: v for k, v in mascot_conf(w.plan).items() if k in base}}
    if int(s["size"]) % 2:
        raise SystemExit(f"mascot size must be even (video frames are 4:2:0), got {s['size']}")
    name = mascot_name(w)
    d, spec = mascot_spec(name)
    if mode == "lipsync":
        image = d / spec["image"]
        still = d / spec.get("still", spec["image"])
        own = [d / f for f in (spec.get("mouths") or {}).values()]
        return {
            **s,
            "mouth": mouth_look(s),
            "mode": mode,
            "name": name,
            "dir": str(d),
            "spec": spec,
            "image": str(image),
            "still": str(still),
            "own_mouths": [str(p) for p in own],
        }
    lp = {**LP_DEFAULTS, **spec.get("liveportrait", {}), "source_max_dim": s["size"]}
    image = d / spec["image"]
    still = d / spec.get("still", spec["image"])
    cam = w.source.get("camera")
    return {
        **s,
        "mode": mode,
        "name": name,
        "image": str(image),
        "still": str(still),
        "image_fp": file_fingerprint(image) if image.exists() else "",
        "still_fp": file_fingerprint(still) if still.exists() else "",
        "camera_fp": file_fingerprint(Path(cam)) if cam and Path(cam).exists() else "",
        "liveportrait": lp,
    }


def _enabled_parts(w: Work) -> set[str] | None:
    parts = mascot_conf(w.plan).get("parts")
    return set(parts) if parts else None


def plan_chunks(tl: dict, chunk_s: float, parts: set[str] | None) -> list[dict]:
    """Group program-contiguous source segments into chunks of at most chunk_s seconds."""
    chunks: list[dict] = []
    cur = None
    for s in segments(tl):
        if parts is not None and s["part"] not in parts:
            cur = None
            continue
        a, b, p = s["src_start"], s["src_end"], s["prog_start"]
        while b - a > 1e-6:
            if (
                cur is None
                or abs(cur["prog_end"] - p) > 1e-6
                or cur["dur"] >= chunk_s - 1e-6
                or cur["part"] != s["part"]
                or a < cur["ranges"][-1][1] - 1e-6  # a jump back in the recording starts a new chunk
            ):
                cur = {"prog_start": p, "prog_end": p, "dur": 0.0, "ranges": [], "part": s["part"]}
                chunks.append(cur)
            take = min(b - a, chunk_s - cur["dur"])
            take = round(take / QUANTUM) * QUANTUM or (b - a)
            cur["ranges"].append([round(a, 6), round(a + take, 6)])
            cur["dur"] = round(cur["dur"] + take, 6)
            cur["prog_end"] = round(cur["prog_end"] + take, 6)
            a += take
            p += take
    return chunks


def _chunk_id(chunk: dict, st: dict) -> str:
    """Named by content: the ranges, the settings and the image, camera and still FILES' contents
    (not their paths), so replacing a mascot image re-animates instead of reusing old chunks."""
    key = json.dumps(
        {
            "r": chunk["ranges"],
            "lp": st["liveportrait"],
            "img": st["image_fp"],
            "cam": st["camera_fp"],
            "fps": st["fps"],
            "h": st["driving_height"],
            "v": 2,
        },
        sort_keys=True,
    )
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _frames(seconds: float, fps: int) -> int:
    return round(seconds * fps)


def _driving_clip(w: Work, chunk: dict, out: Path, st: dict) -> None:
    """Cut the camera to this chunk's kept seconds, at the mascot's frame rate, with exactly one
    frame per 1/fps of kept time (each range cut on its own, then joined)."""
    if out.exists():
        return
    fps = st["fps"]
    inputs: list[str] = []
    chains: list[str] = []
    for i, (a, b) in enumerate(chunk["ranges"]):
        inputs += ["-threads", "1", *_seek_args(a, b), "-i", w.source["camera"]]
        chains.append(f"[{i}:v]{_cfr_chain(a, b, fps)},scale=-2:{st['driving_height']},setsar=1[v{i}]")
    n = len(chunk["ranges"])
    graph = ";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[out]"
    part = out.with_suffix(".part.mp4")
    heavy.run(
        media.ff(
            *inputs,
            "-filter_complex",
            graph,
            "-map",
            "[out]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            str(part),
        ),
        w.log("mascot"),
    )
    part.replace(out)


def _normalize(src: Path, out: Path, n: int, st: dict, w: Work, still: bool = False) -> None:
    if out.exists():
        return
    size = st["size"]
    part = out.with_suffix(".part.mp4")
    if still:
        args = [
            "-loop",
            "1",
            "-framerate",
            str(st["fps"]),
            "-i",
            str(src),
            "-vf",
            f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size}",
        ]
    else:
        args = [
            "-i",
            str(src),
            "-an",
            "-vf",
            f"fps={st['fps']},scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size},"
            f"tpad=stop_mode=clone:stop=-1,trim=end_frame={n}",
        ]
    heavy.run(
        media.ff(
            *args,
            "-frames:v",
            str(n),
            "-r",
            str(st["fps"]),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            str(part),
        ),
        w.log("mascot"),
    )
    part.replace(out)


def _run(w: Work) -> None:
    st = _settings(w)
    tl = read_json(w / "cut" / "timeline.json")
    if st["mode"] == "lipsync":
        info = run_lipsync(w, st, tl, _enabled_parts(w))
        write_json(
            w / "mascot" / "track.json",
            {"mode": "lipsync", "fps": st["fps"], "size": st["size"], "duration": tl["duration"],
             "mascot": st["name"], **info},
        )  # fmt: skip
        return
    _run_liveportrait(w, st, tl)


def _run_liveportrait(w: Work, st: dict, tl: dict) -> None:
    t = config.tools()
    remote = runner.selected() == "remote"
    if not remote and not (t.liveportrait_dir and t.liveportrait_python):
        raise SystemExit(
            "mascot needs LivePortrait: set STUDIO_LIVEPORTRAIT_DIR and STUDIO_LIVEPORTRAIT_PYTHON"
        )
    if not w.source.get("camera"):
        raise SystemExit("mascot: this recording has no camera track to drive the mascot")
    chunks = plan_chunks(tl, st["chunk_seconds"], _enabled_parts(w))
    mdir = w / "mascot"
    for sub in ("driving", "chunks", "pieces"):
        (mdir / sub).mkdir(parents=True, exist_ok=True)

    # 1. Driving clips (light: ffmpeg on a 720p camera, one short chunk at a time).
    jobs = []
    for c in chunks:
        cid = _chunk_id(c, st)
        c["id"] = cid
        drv = mdir / "driving" / f"{cid}.mp4"
        _driving_clip(w, c, drv, st)
        jobs.append({"driving": str(drv), "output": str(mdir / "chunks" / f"{cid}.mp4")})

    # 2. One LivePortrait process, model loaded once, chunks in sequence: here, or on the
    #    remote worker with --runner remote (only the driving clips and the image go up).
    if remote:
        runner.liveportrait_remote(
            {"source": st["image"], "options": st["liveportrait"], "jobs": jobs}, runner.remote_client()
        )
    elif any(not Path(j["output"]).exists() for j in jobs):
        spec = mdir / "lp-jobs.json"
        write_json(spec, {"source": st["image"], "options": st["liveportrait"], "jobs": jobs})
        env = {
            **os.environ,
            "PYTORCH_MPS_HIGH_WATERMARK_RATIO": config.MPS_WATERMARK,
            "PYTORCH_MPS_LOW_WATERMARK_RATIO": config.MPS_LOW_WATERMARK,
            "PYTORCH_ENABLE_MPS_FALLBACK": "1",
            "OMP_NUM_THREADS": "4",
            "PYTHONUNBUFFERED": "1",
        }
        heavy.run(
            [t.liveportrait_python, str(LP_WORKER), str(spec)],
            w.log("mascot"),
            env=env,
            cwd=t.liveportrait_dir,
        )

    # 3. Normalise every piece (exact frame count, one size) and fill gaps with the still image.
    fps = st["fps"]
    pieces = []
    cursor = 0.0
    total = tl["duration"]

    def still_piece(seconds: float) -> None:
        n = _frames(seconds, fps)
        if n <= 0:
            return
        key = f"{n}-{st['still_fp']}-{st['size']}-{fps}"
        out = mdir / "pieces" / f"still-{hashlib.sha1(key.encode()).hexdigest()[:12]}.mp4"
        _normalize(Path(st["still"]), out, n, st, w, still=True)
        pieces.append(out)

    for c in chunks:
        if c["prog_start"] - cursor > 1e-6:
            still_piece(c["prog_start"] - cursor)
        n = _frames(c["dur"], fps)
        out = mdir / "pieces" / f"{c['id']}.mp4"
        _normalize(mdir / "chunks" / f"{c['id']}.mp4", out, n, st, w)
        pieces.append(out)
        cursor = c["prog_end"]
    if total - cursor > 1e-6:
        still_piece(total - cursor)

    listing = mdir / "pieces.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in pieces))
    track = mdir / "track.mp4"
    part = track.with_suffix(".part.mp4")
    heavy.run(
        media.ff("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(part)), w.log("mascot")
    )
    part.replace(track)
    write_json(
        mdir / "track.json",
        {
            "mode": "liveportrait",
            "fps": fps,
            "size": st["size"],
            "duration": total,
            "chunks": len(chunks),
            "mascot": st["name"],
        },
    )


def _inputs(w: Work) -> list[Path]:
    st = _settings(w)
    if st["mode"] == "lipsync":
        return [
            w / "cut" / "timeline.json",
            w / "audio" / "program.wav",
            w / "transcript" / "words.json",
            Path(st["image"]),
            Path(st["still"]),
            *(Path(p) for p in st["own_mouths"]),
        ]
    return [w / "cut" / "timeline.json", Path(w.source["camera"] or ""), Path(st["image"]), Path(st["still"])]


def _params(w: Work) -> dict:
    st = _settings(w)
    parts = {"parts": sorted(_enabled_parts(w) or [])}
    if st["mode"] == "lipsync":
        # cue_jobs: speed only. The mouth's look goes in as its resolved levers, and only when it
        # differs from the original look, so a workdir made before the levers existed stays done.
        keys = ("mode", "name", *(k for k in LIPSYNC_DEFAULTS if k not in ("cue_jobs", *MOUTH_KEYS)))
        look = dict(st["mouth"])
        bob = look.pop("bob")
        original = {k: v for k, v in lipsync_rules.MOUTH_STYLES["current"].items() if k != "bob"}
        return (
            {k: st[k] for k in keys}
            | {"bob_px": bob}
            | ({"mouth": look} if look != original else {})
            | parts
            | {
                "mouths": st["spec"].get("mouths"),
                "mouth_poses": lipsync_step.mouth_poses(st["spec"], st["mouth"]["set"]),
                "versions": [lipsync_step.MOUTHS_VERSION, lipsync_step.CUES_VERSION],
            }
        )
    return {
        k: st[k] for k in ("fps", "size", "chunk_seconds", "driving_height", "liveportrait", "name")
    } | parts


register(
    Step(
        name="mascot",
        summary="make the mascot talk (lip-sync from the audio, or LivePortrait) for the seconds it is on screen",
        run=_run,
        inputs=_inputs,
        outputs=lambda w: [w / "mascot" / "track.mp4"],
        params=_params,
        heavy=True,
        # lipsync: Rhubarb pieces side by side, or LivePortrait once to make a new mouth set
        need_gb=lambda w: 3.0 if mascot_mode(w) == "lipsync" else 6.0,
        enabled=mascot_enabled,
        # --force: read the audio again too (the mascot's own mouth set stays; it is remade
        # whenever its images or poses change)
        clean=lambda w: shutil.rmtree(w / "mascot" / "cues", ignore_errors=True),
        runs_remote=lambda w: mascot_mode(w) == "liveportrait",
    )
)
