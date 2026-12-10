"""privacy-scan and privacy-report.

privacy-scan samples the screen recording (2 fps, reduced to 1280 px wide, keeping only frames
that changed since the last kept one, plus one every 10 s), reads each frame's text with macOS
Vision OCR and flags private information. Only hits are stored (masked), never the OCR text,
and frames with no hits are deleted straight away.

privacy-report turns the flags into a local HTML page; `studio review` serves it so the
owner's choices are saved to privacy/decisions.json, which the render reads.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from .. import config, heavy, media
from ..privacy import build_flags
from ..privacy_rules import Rules, line_severity
from ..workdir import Work, fingerprint, read_json, write_json
from . import Step, register

SAMPLE_FPS = 2
SAMPLE_WIDTH = 1280
MAX_GAP_FRAMES = 20  # force a fresh read at least every 10 s


def _params(w: Work) -> dict:
    p = w.plan.get("privacy", {})
    terms = config.private_terms_file()
    return {
        "fps": p.get("sample_fps", SAMPLE_FPS),
        "width": p.get("sample_width", SAMPLE_WIDTH),
        "level": p.get("ocr", "accurate"),
        "terms": terms.read_text() if terms.exists() else "",
        "rules_version": 4,
    }


def _cache_key(w: Work, p: dict) -> str:
    """What the resume caches (sampled frames, per-frame hits) were made from."""
    return fingerprint([Path(w.source["screen"])], p)


def _reset_if_stale(w: Work, key: str) -> None:
    """Throw away sampled frames and hits made from another recording or other settings.

    Frames with no hits are deleted as soon as they are read, so a new private term or a rules
    change can only be applied by sampling and reading the whole recording again.
    """
    pdir = w / "privacy"
    stamp = pdir / "scan-key.txt"
    if stamp.exists() and stamp.read_text().strip() == key:
        return
    for f in ("frames.json", "hits.jsonl"):
        (pdir / f).unlink(missing_ok=True)
    for d in ("frames", "thumbs"):
        for old in (pdir / d).glob("*.jpg"):
            old.unlink()
    pdir.mkdir(parents=True, exist_ok=True)
    stamp.write_text(key + "\n")


def scan_filter(screen_size: list[int], fps: int, width: int) -> str:
    """Sampling filter with ONE fixed output size: a recording whose size changes partway is
    stretched to it rather than breaking the graph (-reinit_filter 0 keeps the frame numbers
    continuous), and OCR boxes stay in screen_size coordinates, as render applies them."""
    sw, sh = screen_size
    height = max(2, round(width * sh / sw / 2) * 2)
    return f"fps={fps},scale={width}:{height},mpdecimate=max={MAX_GAP_FRAMES},showinfo"


def frame_times(showinfo_log: str) -> dict[int, float]:
    """{frame number: seconds} from ffmpeg showinfo output."""
    pat = r"\bn:\s*(\d+)\s+pts:\s*-?\d+\s+pts_time:\s*([0-9.]+)"
    out: dict[int, float] = {}
    for n, t in re.findall(pat, showinfo_log):
        if int(n) in out:  # the filter graph was rebuilt (e.g. a resolution change): numbers restart
            raise SystemExit("privacy-scan: frame numbers restarted in ffmpeg's output; can't time frames")
        out[int(n)] = float(t)
    return out


def _extract_frames(w: Work, p: dict) -> list[dict]:
    """Sample frames with ffmpeg; returns [{"file", "t"}]."""
    fdir = w / "privacy" / "frames"
    index = w / "privacy" / "frames.json"
    if index.exists():
        return read_json(index)
    fdir.mkdir(parents=True, exist_ok=True)
    for old in fdir.glob("*.jpg"):
        old.unlink()
    log = w.log("privacy-scan")
    vf = scan_filter(w.source["screen_size"], int(p["fps"]), int(p["width"]))
    heavy.run(
        media.ff(
            "-v",
            "info",
            "-reinit_filter",
            "0",
            "-threads",
            str(config.FFMPEG_THREADS),
            "-i",
            w.source["screen"],
            "-t",
            str(w.source["duration"]),
            "-map",
            "0:v:0",
            "-vf",
            vf,
            "-fps_mode",
            "passthrough",
            "-q:v",
            "4",
            str(fdir / "%06d.jpg"),
        ),
        log,
    )
    # Pair files with showinfo's frame numbers rather than trusting the counts to match: the
    # muxer can drop a last frame that showinfo already printed.
    times = frame_times(log.read_text().split("$ ")[-1])
    files = sorted(fdir.glob("*.jpg"))
    frames = []
    for f in files:
        n = int(f.stem) - 1  # image2 numbers files from 1 in output order
        if n not in times:
            raise SystemExit(f"privacy-scan: no timestamp for {f.name}; see {log}")
        frames.append({"file": f.name, "t": round(times[n], 3)})
    write_json(index, frames)
    return frames


def _ocr(path: Path, level: str) -> list[tuple[str, float, list[float]]]:
    from ocrmac import ocrmac  # macOS only

    try:
        import objc

        with objc.autorelease_pool():
            return ocrmac.OCR(str(path), recognition_level=level, language_preference=["en-US"]).recognize()
    except ImportError:
        return ocrmac.OCR(str(path), recognition_level=level).recognize()


def _scan(w: Work) -> None:
    p = _params(w)
    _reset_if_stale(w, _cache_key(w, p))
    frames = _extract_frames(w, p)
    sw, sh = w.source["screen_size"]
    rules = Rules.load(config.private_terms_file())
    hits_path = w / "privacy" / "hits.jsonl"
    done = {}
    if hits_path.exists():
        for line in hits_path.read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # a line cut short by a crash: that frame is read again
            done[rec["file"]] = rec
    fdir = w / "privacy" / "frames"
    if hits_path.exists() and hits_path.stat().st_size:
        with open(hits_path, "rb") as fh:
            fh.seek(-1, 2)
            torn = fh.read(1) != b"\n"
        if torn:
            with open(hits_path, "a") as fh:
                fh.write("\n")
    with open(hits_path, "a") as out:
        for i, fr in enumerate(frames):
            if fr["file"] in done:
                continue
            img = fdir / fr["file"]
            hits = []
            if img.exists():
                for text, _conf, (x, y, bw, bh) in _ocr(img, p["level"]):
                    found = rules.classify(text)
                    if not line_severity(found):
                        continue
                    box = [round(x * sw), round((1 - y - bh) * sh), round((x + bw) * sw), round((1 - y) * sh)]
                    for h in found:
                        hits.append(
                            {
                                "kind": h.kind,
                                "severity": h.severity,
                                "label": h.label,
                                "masked": h.masked,
                                "box": box,
                            }
                        )
            rec = {"file": fr["file"], "t": fr["t"], "hits": hits}
            out.write(json.dumps(rec) + "\n")
            out.flush()
            done[fr["file"]] = rec
            if not hits and img.exists():
                img.unlink()  # nothing private here: don't keep a copy of the screen
            if i % 50 == 0:
                print(
                    f"[studio] privacy-scan: read {i + 1}/{len(frames)} frames", file=sys.stderr, flush=True
                )
    recs = [done[f["file"]] for f in frames if f["file"] in done]
    dur = w.source["duration"]
    for a, b in zip(recs, recs[1:] + [None], strict=True):
        a["until"] = b["t"] if b else dur
    flags = build_flags(recs, dur)
    write_json(
        w / "privacy" / "flags.json",
        {"version": 1, "screen_size": [sw, sh], "frames_read": len(recs), "flags": flags},
    )


register(
    Step(
        name="privacy-scan",
        summary="read the screen with OCR and flag private information",
        run=_scan,
        inputs=lambda w: [Path(w.source["screen"])],
        outputs=lambda w: [w / "privacy" / "flags.json"],
        params=_params,
        heavy=True,
        need_gb=2.0,
        clean=lambda w: (w / "privacy" / "scan-key.txt").unlink(missing_ok=True),
    )
)


# ----------------------------------------------------------------------------- report


def _report(w: Work) -> None:
    from ..report import write_report

    write_report(w)


register(
    Step(
        name="privacy-report",
        summary="write the privacy report (HTML) with a screenshot of every flag",
        run=_report,
        inputs=lambda w: [w / "privacy" / "flags.json"],
        optional_inputs=lambda w: [w / "cut" / "timeline.json"],
        outputs=lambda w: [w / "privacy" / "report.html"],
        params=lambda w: {"pending": (w.plan.get("privacy") or {}).get("pending", "blur"), "v": 2},
    )
)
