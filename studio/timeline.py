"""The cut: which seconds of the source end up where in the finished video.

Pure functions only (no files, no tools), so they are easy to test and reuse in a cloud runner.

Times in the source recording are "source seconds"; times in the finished video are
"program seconds". Every segment boundary is snapped to QUANTUM (1/15 s, two frames at 30 fps)
so the screen at 30 fps, the mascot at 15 fps and the audio at 48 kHz all cut on exactly the
same instants and never drift apart.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

QUANTUM = 1 / 15
FILLERS = {"um", "uh", "umm", "uhh", "uhm", "erm", "mm", "hmm", "mhm"}

Interval = tuple[float, float]


# ----------------------------------------------------------------------------- interval math


def normalize(xs: Iterable[Sequence[float]]) -> list[Interval]:
    """Sort and merge overlapping or touching intervals; drop empty ones."""
    items = sorted((float(a), float(b)) for a, b in xs if b > a)
    out: list[Interval] = []
    for a, b in items:
        if out and a <= out[-1][1] + 1e-9:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def union(*sets: Iterable[Sequence[float]]) -> list[Interval]:
    return normalize(x for s in sets for x in s)


def intersect(xs: Iterable[Sequence[float]], ys: Iterable[Sequence[float]]) -> list[Interval]:
    a, b = normalize(xs), normalize(ys)
    out, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        lo, hi = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if hi > lo:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def subtract(xs: Iterable[Sequence[float]], ys: Iterable[Sequence[float]]) -> list[Interval]:
    out = []
    cuts = normalize(ys)
    for a, b in normalize(xs):
        cur = a
        for c, d in cuts:
            if d <= cur or c >= b:
                continue
            if c > cur:
                out.append((cur, c))
            cur = max(cur, d)
            if cur >= b:
                break
        if cur < b:
            out.append((cur, b))
    return out


def fill_gaps(
    xs: Iterable[Sequence[float]], max_gap: float, protect: Iterable[Sequence[float]] = ()
) -> list[Interval]:
    """Join kept intervals separated by less than max_gap, unless the gap touches a protected cut."""
    xs = normalize(xs)
    prot = normalize(protect)
    out: list[Interval] = []
    for a, b in xs:
        if out and a - out[-1][1] < max_gap and not intersect([(out[-1][1], a)], prot):
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def snap(xs: Iterable[Sequence[float]], q: float = QUANTUM) -> list[Interval]:
    """Widen each interval outward to the quantum grid (never clips a word)."""
    return normalize((math.floor(a / q + 1e-6) * q, math.ceil(b / q - 1e-6) * q) for a, b in xs)


def q_round(t: float, q: float = QUANTUM) -> float:
    return round(t / q) * q


# ----------------------------------------------------------------------------- words


@dataclass(frozen=True)
class Word:
    start: float
    end: float
    text: str

    @property
    def is_filler(self) -> bool:
        return re.sub(r"[^a-z]", "", self.text.lower()) in FILLERS and self.end - self.start < 1.2


def words_from_whisper(doc: dict) -> list[Word]:
    words = []
    for seg in doc.get("segments", []):
        for w in seg.get("words", []) or []:
            if w.get("end", 0) > w.get("start", 0):
                words.append(Word(float(w["start"]), float(w["end"]), str(w["word"]).strip()))
    words.sort(key=lambda w: w.start)
    return words


def word_spans(words: Sequence[Word], before: float = 0.08, after: float = 0.18) -> list[Interval]:
    """Padded spans around every real word (fillers excluded)."""
    return normalize((max(0.0, w.start - before), w.end + after) for w in words if not w.is_filler)


def filler_spans(words: Sequence[Word], margin: float = 0.03) -> list[Interval]:
    """The inside of each filler word, kept clear of its neighbours."""
    out = []
    for i, w in enumerate(words):
        if not w.is_filler:
            continue
        prev_end = words[i - 1].end if i else 0.0
        next_start = words[i + 1].start if i + 1 < len(words) else math.inf
        a, b = max(w.start, prev_end) + margin, min(w.end, next_start) - margin
        if b > a:
            out.append((a, b))
    return out


# ----------------------------------------------------------------------------- building the program


@dataclass
class Tighten:
    silence: bool = True
    fillers: bool = True
    max_gap: float = 0.35  # pauses shorter than this stay in, so speech never sounds chopped
    min_keep: float = 0.25  # drop stray blips shorter than this


def build_timeline(
    program: Sequence[dict],
    duration: float,
    words: Sequence[Word] = (),
    speech: Sequence[Sequence[float]] | None = None,
    tighten: Tighten | None = None,
) -> dict:
    """Turn the plan's program into concrete segments with source and program times.

    program items:
      {"type": "source", "name": "...", "ranges": [[a, b], ...], "exclude": [[a, b], ...]}
      {"type": "card", "name": "...", "duration": 3.0, "text": "...", "subtitle": "..."}
    speech: auto-editor's loud sections (source seconds), or None to keep everything.
    """
    tighten = tighten or Tighten()
    wspans = word_spans(words)
    fspans = filler_spans(words) if tighten.fillers else []
    items = []
    t = 0.0
    for idx, item in enumerate(program):
        kind = item.get("type", "source")
        name = item.get("name") or f"part{idx}"
        if kind == "card":
            dur = q_round(float(item.get("duration", 3.0)))
            items.append(
                {
                    "type": "card",
                    "name": name,
                    "prog_start": round(t, 6),
                    "duration": dur,
                    **_card_fields(item),
                }
            )
            t += dur
            continue
        ranges = item.get("ranges") or [[0, duration]]
        base = intersect(normalize(ranges), [(0.0, duration)])
        excludes = normalize(item.get("exclude", []))
        base = subtract(base, excludes)
        keep = base
        if tighten.silence and speech is not None:
            keep = intersect(union(speech, wspans), base)
        keep = subtract(keep, fspans)
        keep = fill_gaps(keep, tighten.max_gap, protect=union(excludes, fspans))
        keep = [(a, b) for a, b in keep if b - a >= tighten.min_keep]
        keep = intersect(snap(keep), [(0.0, math.floor(duration / QUANTUM) * QUANTUM)])
        segs = []
        for a, b in keep:
            a, b = q_round(a), q_round(b)
            if b <= a:
                continue
            segs.append({"src_start": round(a, 6), "src_end": round(b, 6), "prog_start": round(t, 6)})
            t += b - a
        items.append({"type": "source", "name": name, "segments": segs, **_source_fields(item)})
    return {
        "version": 1,
        "quantum": QUANTUM,
        "duration": round(t, 6),
        "source_duration": duration,
        "items": items,
    }


def _card_fields(item: dict) -> dict:
    return {k: item[k] for k in ("text", "subtitle", "background", "color") if k in item}


def _source_fields(item: dict) -> dict:
    return {k: item[k] for k in ("mascot",) if k in item}


# ----------------------------------------------------------------------------- mapping


def segments(timeline: dict) -> list[dict]:
    """All source segments in program order, each tagged with its part name."""
    out = []
    for item in timeline["items"]:
        if item["type"] == "source":
            for s in item["segments"]:
                out.append({**s, "part": item["name"]})
    return out


def cards(timeline: dict) -> list[dict]:
    return [i for i in timeline["items"] if i["type"] == "card"]


def to_program(
    timeline: dict, src_t: float, part: str | None = None, snap_forward: bool = True
) -> float | None:
    """Where a source moment lands in the finished video.

    If that moment was cut, snap_forward returns the start of the next kept segment.
    When the same source moment appears twice (a hook reused later), part picks which one.
    """
    best = None
    for s in segments(timeline):
        if part and s["part"] != part:
            continue
        if s["src_start"] - 1e-6 <= src_t < s["src_end"] - 1e-9:
            return s["prog_start"] + (src_t - s["src_start"])
        if snap_forward and s["src_start"] >= src_t and (best is None or s["src_start"] < best[0]):
            best = (s["src_start"], s["prog_start"])
    return best[1] if best else None


def to_source(timeline: dict, prog_t: float) -> float | None:
    for s in segments(timeline):
        end = s["prog_start"] + s["src_end"] - s["src_start"]
        if s["prog_start"] - 1e-6 <= prog_t < end:
            return s["src_start"] + (prog_t - s["prog_start"])
    return None


def map_range(timeline: dict, a: float, b: float, part: str | None = None) -> list[Interval]:
    """Program intervals covering the kept parts of source range [a, b)."""
    out = []
    for s in segments(timeline):
        if part and s["part"] != part:
            continue
        lo, hi = max(a, s["src_start"]), min(b, s["src_end"])
        if hi > lo:
            out.append((s["prog_start"] + lo - s["src_start"], s["prog_start"] + hi - s["src_start"]))
    return normalize(out)


def program_words(timeline: dict, words: Sequence[Word]) -> list[Word]:
    """Words that survive the cut, re-timed to program seconds, in program order."""
    out = []
    for s in segments(timeline):
        for w in words:
            if w.end <= s["src_start"] or w.start >= s["src_end"]:
                continue
            if w.is_filler:
                continue
            mid = (w.start + w.end) / 2
            if not (s["src_start"] <= mid < s["src_end"]):
                continue
            a = s["prog_start"] + max(w.start, s["src_start"]) - s["src_start"]
            b = s["prog_start"] + min(w.end, s["src_end"]) - s["src_start"]
            out.append(Word(round(a, 3), round(b, 3), w.text))
    out.sort(key=lambda w: w.start)
    return out


def fmt_clock(t: float) -> str:
    t = max(0, int(t))
    h, m, s = t // 3600, (t % 3600) // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
