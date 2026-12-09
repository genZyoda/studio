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

# A gentler drawing set: the same shapes opened far less, for a calmer mascot. A drawn open mouth
# won't close much by its open ratio alone ("lip" bottoms out near the full set's B), so these
# leave "lip" at 0 and close the mouth with LivePortrait's lip-close offset instead: -30 is a slit,
# -10 a small open mouth. Made once per mascot like the full set, kept in <mascot>/mouths-gentle/.
GENTLE_POSES = {
    "B": {"lip": 0.0, "close": -30},
    "C": {"lip": 0.0, "close": -20},
    "D": {"lip": 0.0, "close": -10},
    "E": {"lip": 0.0, "close": -15, "purse": 6},
    "F": {"lip": 0.0, "close": -25, "purse": 12},
}
MOUTH_SETS = {"full": MOUTH_POSES, "gentle": GENTLE_POSES}

# How much of the mouth set speech may use. "full" is every drawing; "no-wide" never shows the
# widest one (D, Rhubarb's "AA"); "small" keeps to closed, slightly open (B) and small open (C).
MOUTH_RANGES = {
    "full": SHAPE_TO_MOUTH,
    "no-wide": {**SHAPE_TO_MOUTH, "D": "C"},
    "small": {**SHAPE_TO_MOUTH, "D": "C", "E": "C", "F": "B"},
}

# The look of the mouth, as one named style; any single lever can still be set on its own.
#   set     which drawings (MOUTH_SETS)
#   range   how much of the set speech may use (MOUTH_RANGES)
#   hold    frames a mouth stays before it may change, so it never flickers (1: change any frame)
#   fade    frames of crossfade between two mouths instead of a hard cut (0: cut)
#   bob     head lift at full voice, in track pixels (0: no bob)
MOUTH_LEVERS = ("set", "range", "hold", "fade", "bob")
MOUTH_STYLES = {
    "current": {"set": "full", "range": "full", "hold": 1, "fade": 0, "bob": 8},
    "mild": {"set": "full", "range": "no-wide", "hold": 3, "fade": 2, "bob": 4},
    "subtle": {"set": "gentle", "range": "no-wide", "hold": 3, "fade": 2, "bob": 2},
    "very-subtle": {"set": "gentle", "range": "small", "hold": 4, "fade": 3, "bob": 0},
}


def mouth_look(style: str | None, overrides: dict) -> dict:
    """A named style (None or "": current) with any levers given on their own laid over it; checked."""
    style = style or "current"
    if not isinstance(style, str) or style not in MOUTH_STYLES:
        raise ValueError(f"mouth style {style!r}: choose one of {', '.join(MOUTH_STYLES)}")
    look = {**MOUTH_STYLES[style], **{k: v for k, v in overrides.items() if v is not None}}
    if not isinstance(look["set"], str) or look["set"] not in MOUTH_SETS:
        raise ValueError(f"mouth set {look['set']!r}: choose one of {', '.join(MOUTH_SETS)}")
    if not isinstance(look["range"], str) or look["range"] not in MOUTH_RANGES:
        raise ValueError(f"mouth range {look['range']!r}: choose one of {', '.join(MOUTH_RANGES)}")
    for k in ("hold", "fade", "bob"):
        if not isinstance(look[k], int) or isinstance(look[k], bool) or look[k] < (1 if k == "hold" else 0):
            raise ValueError(f"mouth {k} must be a whole number of {'frames' if k != 'bob' else 'pixels'}")
    return look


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
    chunks: Sequence[tuple[float, float, Sequence[tuple[float, float, str]]]],
    total: float,
    fps: int,
    mapping: dict[str, str] = SHAPE_TO_MOUTH,
) -> list[str]:
    """One mouth per frame of the whole program: frame i shows the cue under its middle,
    (i + 0.5) / fps. `chunks` are (program start, program end, cues relative to that start);
    every frame outside a chunk is at rest. `mapping` turns Rhubarb's shapes into drawings
    (one of MOUTH_RANGES)."""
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
                out[i] = mapping[cues[k][2]]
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


def hold_mouths(frames: Sequence[str], hold: int) -> list[str]:
    """Each mouth stays at least `hold` frames once it shows; changes in between are skipped, and
    after that the mouth follows the cues again (at most hold - 1 frames late)."""
    out: list[str] = []
    since = 0
    for k in frames:
        if out and k != out[-1] and since >= hold:
            since = 0
        elif out and k != out[-1]:
            k = out[-1]
        out.append(k)
        since += 1
    return out


def fade_mouths(frames: Sequence[str], fade: int) -> list[tuple[str, str, int]]:
    """Per frame (from, to, step): step 0 shows `to` alone; step j in 1..fade is the j-th of
    `fade` in-between frames from `from` to `to`, starting where the mouth changes. A change in
    the middle of a fade starts the next fade from the mouth it was heading to."""
    out: list[tuple[str, str, int]] = []
    prev, to, step = None, None, 0
    for k in frames:
        if to is None:
            to = k
        elif k != to:
            prev, to, step = to, k, 1 if fade else 0
        elif step:
            step = step + 1 if step < fade else 0
        out.append((prev or to, to, step) if step else (to, to, 0))
    return out


def fade_weight(step: int, fade: int) -> int:
    """How much of the new mouth the step-th in-between frame shows, out of 256."""
    return round(256 * step / (fade + 1))


def _first_diff(a: bytes, b: bytes, lo: int, hi: int) -> int:
    if a[lo:hi] == b[lo:hi]:
        return hi
    while hi - lo > 1:  # a[lo:hi] differs from b[lo:hi]; everything before lo agrees
        mid = (lo + hi) // 2
        if a[lo:mid] != b[lo:mid]:
            hi = mid
        else:
            lo = mid
    return lo


def _last_diff(a: bytes, b: bytes, lo: int, hi: int) -> int:
    """One past the last index in [lo, hi) where a and b differ (lo when they agree)."""
    if a[lo:hi] == b[lo:hi]:
        return lo
    while hi - lo > 1:  # a[lo:hi] differs; everything from hi on agrees
        mid = (lo + hi) // 2
        if a[mid:hi] != b[mid:hi]:
            lo = mid
        else:
            hi = mid
    return hi


def mix_frames(a: bytes, b: bytes, weight: int, planes: Sequence[int]) -> bytes:
    """a and b blended, `weight`/256 of b. Only the bytes that differ are touched (the drawings
    share everything but the mouth), plane by plane (`planes`: each plane's length), so a blend
    costs a sliver of a frame."""
    out = bytearray(a)
    q = max(0, min(256, weight))
    lo = 0
    for n in planes:
        s = _first_diff(a, b, lo, lo + n)
        e = _last_diff(a, b, s, lo + n)
        if e > s:
            out[s:e] = bytes((x * (256 - q) + y * q + 128) >> 8 for x, y in zip(a[s:e], b[s:e], strict=True))
        lo += n
    return bytes(out)
