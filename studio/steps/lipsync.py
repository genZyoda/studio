"""The mascot step's default mode: audio-driven 2D lip-sync.

1. The mouth set: one drawing per mouth shape, made once per mascot and kept in the mascot's
   folder (<mascots>/<name>/mouths/). By default LivePortrait poses the mascot's own open mouth
   (lp_poses.py, a few seconds) and lays each pose over the artist's closed-mouth image, so every
   drawing is the same art and only the mouth changes. A mascot can bring its own drawings
   instead: "mouths": {"X": "x.png", "B": ..., "C": ..., "D": ..., "E": ..., "F": ...}.
2. Mouth cues: Rhubarb Lip Sync reads the finished program audio (with the transcript as its
   dialog, which makes it more accurate), only for the seconds the mascot is on screen, in short
   pieces cut at pauses, a few at a time. Each piece's cues are kept, named by its content, so a
   changed cut only re-reads the pieces that changed.
3. The track: every frame is one of a handful of pre-scaled mouth frames, lifted a few pixels
   with the voice's loudness, piped straight into one ffmpeg encode. Nothing is drawn per frame.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import wave
from array import array
from pathlib import Path

from .. import config, heavy, lipsync, media
from ..timeline import normalize, program_words, words_from_whisper
from ..workdir import Work, file_fingerprint, read_json, write_json

LP_POSES = Path(__file__).resolve().parent.parent / "lp_poses.py"
MOUTHS_VERSION = 1
CUES_VERSION = 1
ENV_RATE = 3000  # Hz: plenty for a loudness envelope


# ----------------------------------------------------------------------------- the mouth set


def mouth_poses(spec: dict, mouth_set: str = "full") -> dict:
    """The LivePortrait poses of a mouth set: mascot.json's "mouth_poses" for the full set (else
    the built-in ones), and "mouth_sets": {"<set>": {...}} for the others."""
    if mouth_set == "full":
        poses = spec.get("mouth_poses", lipsync.MOUTH_POSES)
    else:
        poses = (spec.get("mouth_sets") or {}).get(mouth_set, lipsync.MOUTH_SETS[mouth_set])
    missing = [k for k in lipsync.MOUTHS if k != "X" and k not in poses]
    if missing:
        raise SystemExit(f"mascot.json: the {mouth_set} mouth poses are missing {', '.join(missing)}")
    return poses


def mouths_dir(mdir: Path, mouth_set: str = "full") -> Path:
    """Where a generated mouth set is kept: mouths/ for the full set, mouths-<set>/ for the others."""
    return mdir / ("mouths" if mouth_set == "full" else f"mouths-{mouth_set}")


def mouth_spec(mdir: Path, spec: dict, mouth_set: str = "full") -> dict:
    """What the generated mouth set depends on (also how it's named in mouths.json)."""
    image = mdir / spec["image"]
    still = mdir / spec["still"] if spec.get("still") else None
    return {
        "v": MOUTHS_VERSION,
        "image": file_fingerprint(image),
        "still": file_fingerprint(still) if still else "",
        "poses": mouth_poses(spec, mouth_set),
    }


def own_mouths(mdir: Path, spec: dict) -> dict[str, Path] | None:
    """The mascot's own drawings, if mascot.json lists them."""
    m = spec.get("mouths")
    if not m:
        return None
    missing = [k for k in lipsync.MOUTHS if k not in m]
    if missing:
        raise SystemExit(
            f"mascot.json 'mouths' is missing {', '.join(missing)} (needs {', '.join(lipsync.MOUTHS)})"
        )
    return {k: mdir / m[k] for k in lipsync.MOUTHS}


def ensure_mouths(mdir: Path, spec: dict, log: Path, mouth_set: str = "full") -> dict[str, Path]:
    """The mascot's mouth drawings: its own, the set made earlier, or a new set made now."""
    own = own_mouths(mdir, spec)
    if own:
        return own
    out = mouths_dir(mdir, mouth_set)
    want = mouth_spec(mdir, spec, mouth_set)
    files = {k: out / f"{k}.png" for k in lipsync.MOUTHS}
    if read_json(out / "mouths.json", {}) == want and all(p.exists() for p in files.values()):
        return files
    t = config.tools()
    if not (t.liveportrait_dir and t.liveportrait_python):
        raise SystemExit(
            f"mascot: no {'' if mouth_set == 'full' else mouth_set + ' '}mouth set in {out} yet, "
            "and making one needs LivePortrait "
            "(set STUDIO_LIVEPORTRAIT_DIR and STUDIO_LIVEPORTRAIT_PYTHON), "
            "or list your own drawings under 'mouths' in mascot.json"
        )
    part = out / ".part"
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    poses = [{"name": k, **v} for k, v in want["poses"].items()]
    if spec.get("still"):
        poses.append({"name": "X", "closed": True})
    else:
        poses.append({"name": "X", **lipsync.CLOSED_POSE})
    job = {
        "source": str(mdir / spec["image"]),
        "options": {"flag_do_crop": True},
        "out_dir": str(part),
        "poses": poses,
    }
    if spec.get("still"):
        job["base"] = str(mdir / spec["still"])
    write_json(part / "poses.json", job)
    heavy.run(
        [t.liveportrait_python, str(LP_POSES), str(part / "poses.json")],
        log,
        env={
            **os.environ,
            "PYTORCH_MPS_HIGH_WATERMARK_RATIO": config.MPS_WATERMARK,
            "PYTORCH_MPS_LOW_WATERMARK_RATIO": config.MPS_LOW_WATERMARK,
            "PYTORCH_ENABLE_MPS_FALLBACK": "1",
            "PYTHONUNBUFFERED": "1",
        },
        cwd=t.liveportrait_dir,
    )
    (out / "mouths.json").unlink(missing_ok=True)  # a half-replaced set must never look complete
    for k, p in files.items():
        (part / f"{k}.png").replace(p)
    write_json(out / "mouths.json", want)  # last: the set counts only once every drawing is in
    shutil.rmtree(part, ignore_errors=True)
    return files


# ----------------------------------------------------------------------------- cues


def mascot_spans(tl: dict, parts: set[str] | None) -> list[tuple[float, float]]:
    """Program seconds the mascot is on screen (the kept seconds of its parts; never cards)."""
    spans = []
    for item in tl["items"]:
        if item["type"] != "source" or (parts and item["name"] not in parts):
            continue
        for s in item["segments"]:
            spans.append((s["prog_start"], s["prog_start"] + s["src_end"] - s["src_start"]))
    return normalize(spans)


def _cut_wav(src: Path, a: float, b: float, out: Path) -> str:
    """Copy program seconds [a, b) into their own WAV; returns a hash of the samples."""
    h = hashlib.sha1()
    with wave.open(str(src), "rb") as r:
        rate = r.getframerate()
        r.setpos(min(int(round(a * rate)), r.getnframes()))
        n = max(0, min(int(round(b * rate)), r.getnframes()) - r.tell())
        with wave.open(str(out), "wb") as o:
            o.setnchannels(r.getnchannels())
            o.setsampwidth(r.getsampwidth())
            o.setframerate(rate)
            while n > 0:
                block = r.readframes(min(n, rate * 5))
                if not block:
                    break
                h.update(block)
                o.writeframes(block)
                n -= len(block) // (r.getsampwidth() * r.getnchannels())
    return h.hexdigest()


def cues_for(w: Work, st: dict, tl: dict, parts: set[str] | None) -> list[tuple[float, float, list]]:
    """Rhubarb's cues for every on-screen piece: [(program start, end, cues)]."""
    t = config.tools()
    if not t.rhubarb:
        raise SystemExit(
            "mascot (lipsync) needs Rhubarb Lip Sync: download the build for your OS (macOS, Linux "
            "or Windows) from https://github.com/DanielSWolf/rhubarb-lip-sync/releases and unpack it "
            f"into {config.tools_dir() / 'rhubarb'}, put it on PATH, or set STUDIO_RHUBARB"
        )
    words = program_words(tl, words_from_whisper(read_json(w / "transcript" / "words.json")))
    spans = mascot_spans(tl, parts)
    gaps = lipsync.word_gaps([(x.start, x.end) for x in words])
    pieces = lipsync.split_spans(spans, gaps, st["cue_seconds"])
    cdir = w / "mascot" / "cues"
    cdir.mkdir(parents=True, exist_ok=True)
    # Only finished cues (<hash>.json) are kept between runs, and the logs of pieces that failed
    # (an error message points at them); anything else is a stopped run's.
    for p in cdir.iterdir():
        if p.suffix not in (".json", ".log") or p.name.endswith(".part.json"):
            p.unlink()
    program = w / "audio" / "program.wav"
    found: list[tuple[float, float, Path]] = []
    todo: list[tuple[Path, Path, Path]] = []
    for a, b in pieces:
        dialog = " ".join(x.text for x in words if a <= (x.start + x.end) / 2 < b)
        tmp = cdir / f"piece-{a:.3f}.part.wav"
        audio_hash = _cut_wav(program, a, b, tmp)
        key = json.dumps(
            {"a": audio_hash, "d": dialog, "r": st["recognizer"], "v": CUES_VERSION}, sort_keys=True
        )
        out = cdir / f"{hashlib.sha1(key.encode()).hexdigest()[:12]}.json"
        found.append((a, b, out))
        if out.exists() or any(o == out for _, _, o in todo):  # done, or the same piece twice
            tmp.unlink()
            continue
        wav, txt = out.with_suffix(".wav"), out.with_suffix(".txt")
        tmp.replace(wav)
        txt.write_text(dialog + "\n")
        todo.append((wav, txt, out))

    # One thread each (~200 MB; Rhubarb's default is a thread, and a decoder, per core), a few
    # side by side. pocketSphinx with the transcript is the accurate one (~2.3 CPU-seconds per
    # second of audio under Rosetta); "phonetic" is ~20x cheaper and ignores the transcript.
    runs = []
    for wav, txt, out in todo:
        cmd = [
            t.rhubarb,
            "-q",
            "--threads",
            "1",
            "-f",
            "json",
            "-r",
            st["recognizer"],
            "--extendedShapes",
            "GHX",
        ]
        if txt.read_text().strip():
            cmd += ["-d", str(txt)]  # the transcript: Rhubarb recognises far better knowing the words
        runs.append(([*cmd, "-o", str(out.with_suffix(".part.json")), str(wav)], out.with_suffix(".log")))

    def keep(i: int) -> None:  # each piece is kept the moment it's read, so a stop loses only those running
        wav, txt, out = todo[i]
        out.with_suffix(".part.json").replace(out)
        for p in (wav, txt, out.with_suffix(".log")):
            p.unlink(missing_ok=True)

    heavy.run_many(runs, st["cue_jobs"], on_done=keep)
    return [(a, b, lipsync.parse_cues(read_json(out))) for a, b, out in found]


# ----------------------------------------------------------------------------- the track


def _loudness(w: Work, n: int, fps: int) -> list[float]:
    raw = w / "mascot" / "envelope.s16"
    heavy.run(
        media.ff(
            "-i", str(w / "audio" / "program.wav"), "-ac", "1", "-ar", str(ENV_RATE), "-f", "s16le", str(raw)
        ),
        w.log("mascot"),
    )
    samples = array("h")
    samples.frombytes(raw.read_bytes())
    raw.unlink()
    return lipsync.envelope(samples, ENV_RATE, fps, n)


def _mouth_frames(w: Work, mouths: dict[str, Path], size: int, bob: int) -> dict[str, list[bytes]]:
    """Each drawing scaled once to the track size plus `bob` pixels, then cut at every lift
    0..bob: raw yuv420p frames, a few MB in all."""
    fdir = w / "mascot" / "frames"
    fdir.mkdir(parents=True, exist_ok=True)
    frame_bytes = size * size * 3 // 2
    out = {}
    for k, png in mouths.items():
        raw = fdir / f"{k}.yuv"
        big = size + bob
        heavy.run(
            media.ff(
                "-loop", "1", "-i", str(png),
                "-vf", f"scale={big}:{big}:force_original_aspect_ratio=increase:flags=lanczos,crop={big}:{big},"
                f"crop={size}:{size}:{bob // 2}:n,format=yuv420p",
                "-frames:v", str(bob + 1), "-f", "rawvideo", str(raw),
            ),
            w.log("mascot"),
        )  # fmt: skip
        data = raw.read_bytes()
        raw.unlink()
        out[k] = [data[i * frame_bytes : (i + 1) * frame_bytes] for i in range(bob + 1)]
    return out


def mouth_track(shapes: list[str], lifts: list[int], fade: int, frames: dict[str, list[bytes]], size: int):
    """The track's raw frames in order: each frame's mouth at its lift, and the in-between frames
    of a crossfade blended once and reused (a handful of distinct blends in a whole video)."""
    planes = (size * size, size * size // 4, size * size // 4)
    blends: dict[tuple[str, str, int, int], bytes] = {}
    for (a, b, step), lift in zip(lipsync.fade_mouths(shapes, fade), lifts, strict=True):
        if not step:
            yield frames[b][lift]
            continue
        key = (a, b, step, lift)
        if key not in blends:
            blends[key] = lipsync.mix_frames(
                frames[a][lift], frames[b][lift], lipsync.fade_weight(step, fade), planes
            )
        yield blends[key]


def run_lipsync(w: Work, st: dict, tl: dict, parts: set[str] | None) -> dict:
    mdir = w / "mascot"
    mdir.mkdir(parents=True, exist_ok=True)
    mascot_dir, spec, look = Path(st["dir"]), st["spec"], st["mouth"]
    mouths = ensure_mouths(mascot_dir, spec, w.log("mascot"), look["set"])
    chunks = cues_for(w, st, tl, parts)
    fps, size, bob = st["fps"], st["size"], look["bob"]
    total = tl["duration"]
    shapes = lipsync.frame_mouths(chunks, total, fps, lipsync.MOUTH_RANGES[look["range"]])
    shapes = lipsync.hold_mouths(shapes, look["hold"])
    lifts = lipsync.bob_offsets(_loudness(w, len(shapes), fps), bob) if bob else [0] * len(shapes)
    frames = _mouth_frames(w, mouths, size, bob)

    def feed(pipe) -> None:
        for frame in mouth_track(shapes, lifts, look["fade"], frames, size):
            pipe.write(frame)

    track = mdir / "track.mp4"
    part = track.with_suffix(".part.mp4")
    heavy.run(
        media.ff(
            "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{size}x{size}", "-r", str(fps), "-i", "-",
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "animation", "-crf", "16",
            "-threads", str(config.FFMPEG_THREADS), "-pix_fmt", "yuv420p", str(part),
        ),
        w.log("mascot"),
        feed=feed,
    )  # fmt: skip
    part.replace(track)
    counts = {k: shapes.count(k) for k in lipsync.MOUTHS}
    return {"frames": len(shapes), "pieces": len(chunks), "mouth_frames": counts}
