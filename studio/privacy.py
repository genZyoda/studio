"""Privacy scan logic: OCR'd frames -> flags -> the blur list the render uses.

Pure functions here; the steps in steps/privacy.py do the file and tool work.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from .privacy_rules import AUTO, REVIEW

PAD_S = 0.5  # one sample interval at 2 fps: covers text that appeared just before it was sampled
BOX_PAD = 8  # pixels of extra blur around a flagged line


def iou(a: Sequence[float], b: Sequence[float]) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if inter <= 0:
        return 0.0
    area = lambda r: (r[2] - r[0]) * (r[3] - r[1])  # noqa: E731
    return inter / (area(a) + area(b) - inter)


def build_flags(frames: Sequence[dict], duration: float) -> list[dict]:
    """Merge per-frame hits into flags with a time span and one box.

    frames: [{"t": seconds, "until": seconds, "file": str, "hits": [{"kind", "severity", "label",
    "masked", "box": [x0, y0, x1, y1]}]}] sorted by t. "until" is when the next sampled frame
    starts: frames in between were dropped as unchanged, so a hit lasts at least until then.
    """
    open_flags: list[dict] = []
    done: list[dict] = []
    for fr in frames:
        still_open = []
        matched_ids = set()
        for h in fr["hits"]:
            match = None
            for f in open_flags:
                if (
                    id(f) not in matched_ids  # each flag continues at most one hit per frame
                    and f["kind"] == h["kind"]
                    and f["label"] == h["label"]
                    and iou(f["last_box"], h["box"]) > 0.5
                ):
                    match = f
                    break
            if match:
                match["t1"] = fr["until"]
                match["last_box"] = h["box"]
                match["box"] = [
                    min(match["box"][0], h["box"][0]),
                    min(match["box"][1], h["box"][1]),
                    max(match["box"][2], h["box"][2]),
                    max(match["box"][3], h["box"][3]),
                ]
                match["severity"] = AUTO if AUTO in (match["severity"], h["severity"]) else REVIEW
                match["samples"] += 1
                matched_ids.add(id(match))
                still_open.append(match)
            else:
                nf = {
                    "kind": h["kind"],
                    "label": h["label"],
                    "masked": h.get("masked", ""),
                    "severity": h["severity"],
                    "t0": fr["t"],
                    "t1": fr["until"],
                    "box": list(h["box"]),
                    "last_box": list(h["box"]),
                    "frame": fr["file"],
                    "samples": 1,
                }
                matched_ids.add(id(nf))
                still_open.append(nf)
        for f in open_flags:
            if id(f) not in matched_ids:
                done.append(f)
        open_flags = still_open
    done.extend(open_flags)
    out = []
    for f in sorted(done, key=lambda f: (f["t0"], f["box"][1])):
        f.pop("last_box", None)
        f["t0"] = round(max(0.0, f["t0"] - PAD_S), 3)
        f["t1"] = round(min(duration, f["t1"] + PAD_S), 3)
        key = f"{f['kind']}|{f['label']}|{round(f['t0'])}|{[round(v / 16) for v in f['box']]}"
        f["id"] = hashlib.sha1(key.encode()).hexdigest()[:10]
        out.append(f)
    return out


def decide(flags: Sequence[dict], decisions: dict, pending: str = "blur") -> list[dict]:
    """Which flags get blurred: auto ones unless undone, review ones if confirmed (or pending,
    when the plan says to blur pending ones, the safe default)."""
    chosen = decisions.get("flags", {})
    out = []
    for f in flags:
        d = chosen.get(f["id"])
        if d is None:
            d = "blur" if f["severity"] == AUTO else pending
        if d == "blur":
            out.append(f)
    return out


def blur_boxes(flags: Sequence[dict], manual: Sequence[dict], size: tuple[int, int]) -> list[dict]:
    """Blur regions for the render, in source screen pixels and source seconds.

    Regions with the same (rounded) box are merged so the filter graph stays small.
    """
    w, h = size
    groups: dict[tuple, list[tuple[float, float]]] = {}
    items = [(f["box"], f["t0"], f["t1"], "") for f in flags]
    items += [
        ([m["x"], m["y"], m["x"] + m["w"], m["y"] + m["h"]], m["t0"], m["t1"], m.get("style") or "")
        for m in manual
    ]
    for box, t0, t1, style in items:
        x0 = max(2, int(box[0]) - BOX_PAD)
        y0 = max(2, int(box[1]) - BOX_PAD)
        x1 = min(w - 2, int(box[2]) + BOX_PAD)
        y1 = min(h - 2, int(box[3]) + BOX_PAD)
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        key = (x0 // 8 * 8, y0 // 8 * 8, -(-x1 // 8) * 8, -(-y1 // 8) * 8, style)
        groups.setdefault(key, []).append((t0, t1))
    out = []
    for (x0, y0, x1, y1, style), spans in groups.items():
        spans.sort()
        merged: list[list[float]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        x0, y0, x1, y1 = max(x0, 2), max(y0, 2), min(x1, w - 2), min(y1, h - 2)
        box = {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "spans": merged}
        out.append(box | {"style": style} if style else box)
    return out
