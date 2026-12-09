"""`studio init` (describe a recording) and the prep-audio step."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from .. import heavy, media
from ..workdir import Work, read_json, write_json
from . import Step, register


def slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
    return s or "recording"


def describe_cap(cap_dir: Path, mic: Path | None = None, camera: Path | None = None) -> dict:
    """Read a Cap (cap.so) studio recording folder: separate screen, camera and mic tracks.

    `mic` / `camera` replace Cap's own tracks, e.g. the audio of Cap's exported result.mp4,
    which carries its enhanced audio and lines up with the recording.
    """
    cap_dir = Path(cap_dir).expanduser().resolve()
    meta = read_json(cap_dir / "recording-meta.json")
    segs = meta.get("segments") or []
    if not segs:
        raise SystemExit(f"{cap_dir}: no segments in recording-meta.json")
    if len(segs) > 1:
        raise SystemExit(f"{cap_dir}: {len(segs)} segments; studio handles single-segment recordings for now")
    seg = segs[0]
    screen = cap_dir / seg["display"]["path"]
    if camera is None and seg.get("camera"):
        camera = cap_dir / seg["camera"]["path"]
    if mic is None and seg.get("mic"):
        mic = cap_dir / seg["mic"]["path"]
    starts = {k: float(seg[k].get("start_time") or 0.0) for k in ("display", "camera", "mic") if seg.get(k)}
    if starts and max(starts.values()) - min(starts.values()) > 0.02:
        # Not handled yet: tracks are assumed to start together. Say so rather than drift quietly.
        print(
            f"[studio] warning: Cap tracks start at different times {starts}; expect a sync offset",
            file=sys.stderr,
        )
    layout = {"x": "right", "y": "bottom", "size": 30.0, "rounding": 100.0}
    cfg_path = cap_dir / "project-config.json"
    if cfg_path.exists():
        cam = read_json(cfg_path).get("camera", {})
        pos = cam.get("position", {})
        layout = {
            "x": pos.get("x", "right"),
            "y": pos.get("y", "bottom"),
            "size": float(cam.get("size", 30.0)),
            "rounding": float(cam.get("rounding", 100.0)),
            "hidden": bool(cam.get("hide", False)),
        }
    return describe_files(
        screen,
        camera,
        mic,
        name=meta.get("pretty_name") or cap_dir.stem,
        kind="cap",
        origin=cap_dir,
        camera_layout=layout,
    )


def describe_files(
    screen: Path,
    camera: Path | None,
    mic: Path | None,
    name: str,
    kind: str = "files",
    origin: Path | None = None,
    camera_layout: dict | None = None,
) -> dict:
    screen = Path(screen).expanduser().resolve()
    for p in (screen, camera, mic):
        if p is not None and not Path(p).exists():
            raise SystemExit(f"not found: {p}")
    sinfo = media.video_info(screen)
    durations = [media.duration(screen)]
    cinfo = None
    if camera:
        cinfo = media.video_info(camera)
        durations.append(media.duration(camera))
    if mic:
        durations.append(media.duration(mic))
    return {
        "version": 1,
        "kind": kind,
        "name": name,
        "origin": str(origin) if origin else None,
        "screen": str(screen),
        "screen_size": [sinfo["width"], sinfo["height"]],
        "screen_fps": sinfo["fps"],
        "camera": str(Path(camera).resolve()) if camera else None,
        "camera_size": [cinfo["width"], cinfo["height"]] if cinfo else None,
        "mic": str(Path(mic).resolve()) if mic else None,
        "audio_from": "mic" if mic else "screen",
        "duration": round(min(durations), 3),
        "camera_layout": camera_layout or {"x": "right", "y": "bottom", "size": 30.0, "rounding": 100.0},
    }


def init_work(work: Work, source: dict) -> None:
    work.path.mkdir(parents=True, exist_ok=True)
    existing = work / "source.json"
    if existing.exists() and read_json(existing) == source:
        return
    write_json(existing, source)


# ----------------------------------------------------------------------------- prep-audio


def _audio_in(w: Work) -> Path:
    s = w.source
    return Path(s["mic"] or s["screen"])


def _run_prep(w: Work) -> None:
    src = _audio_in(w)
    out48, out16 = w / "audio" / "mic48k.wav", w / "audio" / "mic16k.wav"
    out48.parent.mkdir(parents=True, exist_ok=True)
    dur = str(w.source["duration"])
    heavy.run(
        media.ff(
            "-i",
            str(src),
            "-t",
            dur,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-c:a",
            "pcm_s16le",
            str(out48.with_suffix(".part.wav")),
        ),
        w.log("prep-audio"),
    )
    out48.with_suffix(".part.wav").replace(out48)
    heavy.run(
        media.ff(
            "-i",
            str(out48),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(out16.with_suffix(".part.wav")),
        ),
        w.log("prep-audio"),
    )
    out16.with_suffix(".part.wav").replace(out16)


register(
    Step(
        name="prep-audio",
        summary="decode the microphone to 48 kHz and 16 kHz mono WAV",
        run=_run_prep,
        inputs=lambda w: [w / "source.json", _audio_in(w)],
        outputs=lambda w: [w / "audio" / "mic48k.wav", w / "audio" / "mic16k.wav"],
    )
)
