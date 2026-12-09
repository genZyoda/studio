"""look: a few dozen screen frames, and the text on them, for the model that plans the edit.

It runs only when a plan is being requested (`studio plan` creates plan/request/). The frames
are picked at the screen changes the privacy scan found, plus at least one a minute, at most
`most` of them, 960 px wide. Every region the privacy scan flagged at that moment (whatever the
owner later decides about it) and every manual blur box is painted over before the frame is
saved or read. Each frame is then read with macOS Vision OCR, and any line the privacy rules
flag is replaced with "[private: kind]" before it is stored. Frames and text stay in the work
folder (look/).
"""

from __future__ import annotations

import sys
from pathlib import Path

from .. import config, heavy, media
from ..planning import pick_frames, screen_changes
from ..privacy import blur_boxes
from ..privacy_rules import Rules, line_severity
from ..workdir import Work, read_json, write_json
from . import Step, register

DEFAULTS = {"most": 48, "every": 60.0, "width": 960, "level": "accurate", "v": 2}


def _params(w: Work) -> dict:
    terms = config.private_terms_file()
    return {
        **DEFAULTS,
        **{k: v for k, v in ((w.plan.get("look") or {}).items()) if k in DEFAULTS},
        # A new private term or rules change must re-read the frames, as it does privacy-scan.
        "terms": terms.read_text() if terms.exists() else "",
        "rules_version": 3,
        "manual": (w.plan.get("privacy") or {}).get("manual", []),
    }


def masks_at(boxes: list[dict], t: float, margin: float = 0.5) -> list[dict]:
    """The blur boxes on screen at source second t (a little margin either side)."""
    return [b for b in boxes if any(a - margin <= t <= e + margin for a, e in b["spans"])]


def frame_filter(boxes: list[dict], screen_size: list[int], width: int) -> str:
    sw, sh = screen_size
    fill = [f"drawbox=x={b['x']}:y={b['y']}:w={b['w']}:h={b['h']}:color=black:t=fill" for b in boxes]
    return ",".join([f"scale={sw}:{sh}", *fill, f"scale={width}:-2"])


def redact(lines: list[str], rules: Rules) -> list[str]:
    out = []
    for text in lines:
        found = rules.classify(text)
        if line_severity(found):
            out.append(f"[private: {', '.join(sorted({h.label for h in found}))}]")
        else:
            out.append(text)
    return out


def _ocr_lines(path: Path, level: str) -> list[str]:
    try:
        from .privacy import _ocr
    except ImportError:
        return []
    try:
        found = _ocr(path, level)
    except ImportError:  # no ocrmac (not macOS, or the privacy extra isn't installed)
        return []
    # Vision returns boxes with the origin at the bottom left: read top to bottom, left to right.
    found.sort(key=lambda r: (-round(r[2][1] + r[2][3], 2), r[2][0]))
    return [t for t, _c, _b in found]


def _run(w: Work) -> None:
    p = _params(w)
    duration = float(w.source["duration"])
    frames = read_json(w / "privacy" / "frames.json", [])
    times = pick_frames(screen_changes(frames), duration, int(p["most"]), float(p["every"]))
    fdir = w / "look" / "frames"
    fdir.mkdir(parents=True, exist_ok=True)
    for old in fdir.glob("*.jpg"):
        old.unlink()
    rules = Rules.load(config.private_terms_file())
    flags = read_json(w / "privacy" / "flags.json", {"flags": []})["flags"]
    boxes = blur_boxes(flags, p["manual"], tuple(w.source["screen_size"]))
    out = []
    for i, t in enumerate(times):
        img = fdir / f"{i:03d}.jpg"
        heavy.run(
            media.ff(
                "-ss",
                f"{t:.3f}",
                "-i",
                w.source["screen"],
                "-frames:v",
                "1",
                "-vf",
                frame_filter(masks_at(boxes, t), w.source["screen_size"], int(p["width"])),
                "-q:v",
                "5",
                str(img),
            ),
            w.log("look"),
        )
        text = redact(_ocr_lines(img, p["level"]), rules) if img.exists() else []
        out.append({"t": t, "file": str(img.relative_to(w.path)), "text": "\n".join(text)})
        if i % 10 == 0:
            print(f"[studio] look: {i + 1}/{len(times)} frames", file=sys.stderr, flush=True)
    write_json(w / "look" / "frames.json", {"version": 1, "frames": out})


register(
    Step(
        name="look",
        summary="sample screen frames and their (redacted) text for the edit planner",
        run=_run,
        inputs=lambda w: [
            Path(w.source["screen"]),
            w / "privacy" / "frames.json",
            w / "privacy" / "flags.json",
        ],
        outputs=lambda w: [w / "look" / "frames.json"],
        params=_params,
        heavy=True,
        need_gb=1.0,
        enabled=lambda w: (w / "plan" / "request").exists(),
    )
)
