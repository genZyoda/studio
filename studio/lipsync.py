"""Audio-driven 2D lip-sync: the pure parts (no files, no processes), so they can be tested.

Rhubarb Lip Sync turns speech into timed mouth cues (shapes A-H and X, the classic
Hanna-Barbera set). The mascot step shows one drawn mouth per cue, frame by frame, and moves
the head a few pixels with the voice's loudness.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

MODES = ("lipsync", "liveportrait")  # the mascot step's modes; lipsync is the default

# Rhubarb's shapes -> the mouth drawings a mascot needs. A (M/B/P) is the closed mouth, G (F/V)
# the slightly open one with teeth, H (L) the open one; X is rest.
SHAPES = ("A", "B", "C", "D", "E", "F", "G", "H", "X")
MOUTHS = ("X", "B", "C", "D", "E", "F")
SHAPE_TO_MOUTH = {"A": "X", "B": "B", "C": "C", "D": "D", "E": "E", "F": "F", "G": "B", "H": "C", "X": "X"}

# How LivePortrait poses the mascot's own open mouth for each drawing (see lp_poses.py). X is the
# artist's closed-mouth image when the mascot has one.
MOUTH_POSES = {
    "B": {"lip": 0.15, "grin": 6},
    "C": {"lip": 0.38},
    "D": {"lip": 0.7},
    "E": {"lip": 0.3, "purse": 12},
    "F": {"lip": 0.1, "purse": 25},
}
CLOSED_POSE = {"lip": 0.0, "close": -60}  # only for a mascot without a closed-mouth image


def split_spans(
    spans: Sequence[tuple[float, float]], gaps: Sequence[tuple[float, float]], max_s: float
) -> list[tuple[float, float]]:
    """Cut each span into pieces of at most max_s seconds, preferring to cut in the middle of the
    longest pause (from `gaps`, the silences between words) in the last quarter of each piece,
    so a cut rarely falls inside a word."""
    out: list[tuple[float, float]] = []
    for a, b in spans:
        while b - a > max_s + 1e-6:
            lo, hi = a + 0.75 * max_s, a + max_s
            best, best_len = hi, -1.0
            for g0, g1 in gaps:
                mid = (g0 + g1) / 2
                if lo <= mid <= hi and g1 - g0 > best_len:
                    best, best_len = mid, g1 - g0
            cut = round(best, 3)
            out.append((a, cut))
            a = cut
        if b - a > 1e-6:
            out.append((a, b))
    return out


def word_gaps(words: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """The pauses between consecutive (start, end) words."""
    ws = sorted(words)
    return [(ws[i][1], ws[i + 1][0]) for i in range(len(ws) - 1) if ws[i + 1][0] > ws[i][1]]


def parse_cues(doc: dict) -> list[tuple[float, float, str]]:
    """Rhubarb's JSON export -> [(start, end, shape)], unknown shapes read as rest."""
    out = []
    for c in doc.get("mouthCues", []):
        shape = str(c.get("value", "X"))
        out.append((float(c["start"]), float(c["end"]), shape if shape in SHAPES else "X"))
    return out


def frame_mouths(
    chunks: Sequence[tuple[float, float, Sequence[tuple[float, float, str]]]], total: float, fps: int
) -> list[str]:
    """One mouth per frame of the whole program: frame i shows the cue under its middle,
    (i + 0.5) / fps. `chunks` are (program start, program end, cues relative to that start);
    every frame outside a chunk is at rest."""
    n = round(total * fps)
    out = ["X"] * n
    for start, end, cues in chunks:
        first = max(0, math.ceil(start * fps - 0.5))
        last = min(n, math.ceil(end * fps - 0.5))
        k = 0
        for i in range(first, last):
            t = (i + 0.5) / fps - start
            while k < len(cues) - 1 and cues[k][1] <= t:
                k += 1
            if cues and cues[k][0] <= t < cues[k][1]:
                out[i] = SHAPE_TO_MOUTH[cues[k][2]]
    return out


def envelope(samples: Sequence[int], rate: int, fps: int, n: int) -> list[float]:
    """Loudness per frame (RMS over the frame's samples), 0..1 against the loud end of speech
    (the 95th percentile of frames that aren't silent), smoothed: a quick rise, a slow fall."""
    per = rate / fps
    raw = []
    for i in range(n):
        a, b = int(i * per), int((i + 1) * per)
        block = samples[a:b]
        raw.append(math.sqrt(sum(s * s for s in block) / len(block)) if block else 0.0)
    voiced = sorted(r for r in raw if r > 0)
    if not voiced:
        return [0.0] * n
    floor = voiced[len(voiced) // 10]  # the quiet end of the room, not speech
    top = voiced[min(len(voiced) - 1, int(len(voiced) * 0.95))]
    span = max(top - floor, 1e-9)
    out, level = [], 0.0
    for r in raw:
        x = min(max((r - floor) / span, 0.0), 1.0)
        level = level + (x - level) * (0.5 if x > level else 0.12)
        out.append(level)
    return out


def bob_offsets(env: Sequence[float], max_px: int) -> list[int]:
    """Head lift in whole pixels per frame, moving at most one pixel a frame so it never jumps."""
    out, cur = [], 0
    for e in env:
        target = round(min(max(e, 0.0), 1.0) * max_px)
        cur += (target > cur) - (target < cur)
        out.append(cur)
    return out
