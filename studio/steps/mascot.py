"""mascot: animate a mascot image with the speaker's own face (LivePortrait), only for the seconds
it is on screen, and lay it out as one track timed to the finished video.

Mascots live in folders under config.mascots_dir() (`--mascot <name>` or plan.mascot.name):

  <mascots>/<name>/mascot.json   {"image": "open.png", "still": "closed.png",
                                  "liveportrait": {...LivePortrait options...}}
  <mascots>/<name>/open.png      the mascot with its mouth OPEN (LivePortrait closes it to
                                 match the speaker; a closed-mouth source can't open)

How memory stays low:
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
from pathlib import Path

from .. import config, heavy, media
from ..timeline import QUANTUM, segments
from ..workdir import Work, read_json, write_json
from . import Step, register

LP_WORKER = Path(__file__).resolve().parent.parent / "lp_worker.py"
DEFAULTS = {"fps": 15, "size": 512, "chunk_seconds": 20, "driving_height": 360}
LP_DEFAULTS = {
    "flag_crop_driving_video": True,
    "flag_normalize_lip": True,
    "driving_multiplier": 1.5,
    "flag_pasteback": True,
    "flag_do_crop": True,
    "flag_stitching": True,
    "flag_relative_motion": True,
}


def mascot_name(w: Work) -> str | None:
    env = os.environ.get("STUDIO_MASCOT")
    return env or (w.plan.get("mascot") or {}).get("name")


def mascot_spec(name: str) -> tuple[Path, dict]:
    d = config.mascots_dir() / name
    f = d / "mascot.json"
    if not f.exists():
        raise SystemExit(f"mascot {name!r} not found: expected {f} (see `studio mascots`)")
    spec = read_json(f)
    return d, spec


def _settings(w: Work) -> dict:
    s = {**DEFAULTS, **{k: v for k, v in (w.plan.get("mascot") or {}).items() if k in DEFAULTS}}
    name = mascot_name(w)
    d, spec = mascot_spec(name)
    lp = {**LP_DEFAULTS, **spec.get("liveportrait", {}), "source_max_dim": s["size"]}
    return {
        **s,
        "name": name,
        "image": str(d / spec["image"]),
        "still": str(d / spec.get("still", spec["image"])),
        "liveportrait": lp,
    }


def _enabled_parts(w: Work) -> set[str] | None:
    parts = (w.plan.get("mascot") or {}).get("parts")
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
            if cur is None or abs(cur["prog_end"] - p) > 1e-6 or cur["dur"] >= chunk_s - 1e-6:
                cur = {"prog_start": p, "prog_end": p, "dur": 0.0, "ranges": []}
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
    key = json.dumps(
        {
            "r": chunk["ranges"],
            "lp": st["liveportrait"],
            "img": st["image"],
            "fps": st["fps"],
            "h": st["driving_height"],
        },
        sort_keys=True,
    )
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _frames(seconds: float, fps: int) -> int:
    return round(seconds * fps)


def _driving_clip(w: Work, chunk: dict, out: Path, st: dict) -> None:
    """Cut the camera to this chunk's kept seconds, at the mascot's frame rate."""
    if out.exists():
        return
    s0 = chunk["ranges"][0][0]
    s1 = chunk["ranges"][-1][1]
    eps = 0.25 / st["fps"]
    sel = "+".join(f"between(t,{a - s0 - eps:.4f},{b - s0 - eps:.4f})" for a, b in chunk["ranges"])
    n = _frames(chunk["dur"], st["fps"])
    vf = (
        f"fps={st['fps']},select='{sel}',setpts=N/({st['fps']}*TB),scale=-2:{st['driving_height']},"
        f"tpad=stop_mode=clone:stop_duration=1"
    )
    part = out.with_suffix(".part.mp4")
    heavy.run(
        media.ff(
            "-ss",
            f"{s0:.4f}",
            "-t",
            f"{s1 - s0 + 0.5:.4f}",
            "-i",
            w.source["camera"],
            "-an",
            "-vf",
            vf,
            "-frames:v",
            str(n),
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
            "tpad=stop_mode=clone:stop_duration=2",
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
    t = config.tools()
    if not (t.liveportrait_dir and t.liveportrait_python):
        raise SystemExit(
            "mascot needs LivePortrait: set STUDIO_LIVEPORTRAIT_DIR and STUDIO_LIVEPORTRAIT_PYTHON"
        )
    if not w.source.get("camera"):
        raise SystemExit("mascot: this recording has no camera track to drive the mascot")
    st = _settings(w)
    tl = read_json(w / "cut" / "timeline.json")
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

    # 2. One LivePortrait process, model loaded once, chunks in sequence.
    if any(not Path(j["output"]).exists() for j in jobs):
        spec = mdir / "lp-jobs.json"
        write_json(spec, {"source": st["image"], "options": st["liveportrait"], "jobs": jobs})
        env = {
            **os.environ,
            "PYTORCH_MPS_HIGH_WATERMARK_RATIO": config.MPS_WATERMARK,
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
        out = mdir / "pieces" / f"still-{n}-{_chunk_id({'ranges': [[n]]}, st)}.mp4"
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
        {"fps": fps, "size": st["size"], "duration": total, "chunks": len(chunks), "mascot": st["name"]},
    )


def _inputs(w: Work) -> list[Path]:
    st = _settings(w)
    return [w / "cut" / "timeline.json", Path(w.source["camera"] or ""), Path(st["image"]), Path(st["still"])]


def _params(w: Work) -> dict:
    st = _settings(w)
    return {k: st[k] for k in ("fps", "size", "chunk_seconds", "driving_height", "liveportrait", "name")} | {
        "parts": sorted(_enabled_parts(w) or [])
    }


register(
    Step(
        name="mascot",
        summary="animate the mascot with LivePortrait for the seconds it is on screen",
        run=_run,
        inputs=_inputs,
        outputs=lambda w: [w / "mascot" / "track.mp4"],
        params=_params,
        heavy=True,
        need_gb=6.0,
        enabled=lambda w: bool(mascot_name(w)) and bool(w.source.get("camera")),
    )
)
