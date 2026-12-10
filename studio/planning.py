"""The editorial plan, decided by a model: the request it reads, the check it must pass, and a
comparison of two plans.

studio never calls a model itself. `studio plan` writes a compact request (the transcript as
timed lines, the pauses, the screen changes with what the screen said, a few frames to look at
and the plan's JSON schema); the agent running studio (Claude Code, Codex, ... on the owner's own
subscription) writes the plan; `studio plan --check` validates it, snaps its cut edges to word
edges and installs it as plan/edit.json. Everything here is pure: no files, no tools.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Sequence

from . import lipsync
from .timeline import Word, intersect, normalize, subtract

REQUEST_VERSION = 1
CUT_KINDS = (
    "retake",
    "false-start",
    "tangent",
    "dead-end",
    "repeat",
    "dead-air",
    "off-topic",
    "private",
    "other",
)
CLIP_MIN_S, CLIP_MAX_S = 5.0, 180.0
EDGE_TOLERANCE = 0.5  # a range may end this far past the recording; it is clamped
SNAP_FORWARD_S = 2.0  # a chapter or thumbnail this close before kept seconds moves onto them

# The plan as JSON Schema, for the request (the agent writes to it) and for docs/plan-format.md.
# `check_plan` is the real gate: it also checks times against the recording and the transcript.
PLAN_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "studio plan (plan/edit.json)",
    "type": "object",
    "required": ["version", "title", "program"],
    "properties": {
        "version": {"const": 1},
        "title": {"type": "string", "description": "working title"},
        "summary": {
            "type": "string",
            "description": "two or three sentences: what the video is and who it is for",
        },
        "overlays": {
            "type": "array",
            "description": "on-screen extras: a short clip over the camera bubble and/or a line of text, from a source moment",
            "items": {
                "type": "object",
                "required": ["source_time"],
                "properties": {
                    "source_time": {"type": "number"},
                    "part": {"type": "string"},
                    "duration": {"type": "number", "minimum": 0.3, "maximum": 30},
                    "text": {"type": "string"},
                    "position": {"enum": ["top", "center", "bottom"]},
                    "video": {"type": "string", "description": "clip laid over the camera bubble (path)"},
                    "crop": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                    "clip_in": {"type": "number", "minimum": 0},
                    "why": {"type": "string"},
                },
            },
        },
        "checks": {
            "type": "array",
            "description": (
                "moments the owner should look at or listen to before posting; they show at the top "
                "of the review page"
            ),
            "items": {
                "type": "object",
                "required": ["kind", "source_in", "note"],
                "properties": {
                    "kind": {"enum": ["listen", "check", "privacy"]},
                    "source_in": {"type": "number"},
                    "source_out": {"type": "number"},
                    "note": {"type": "string", "description": "what to look or listen for, in a sentence"},
                    "box": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "privacy only: [x0, y0, x1, y1] in screen pixels to suggest a blur",
                    },
                },
            },
        },
        "program": {
            "type": "array",
            "minItems": 1,
            "description": "parts in the order they play; times are source seconds",
            "items": {
                "oneOf": [
                    {
                        "type": "object",
                        "required": ["type", "name", "ranges"],
                        "properties": {
                            "type": {"const": "source"},
                            "name": {"type": "string"},
                            "ranges": {"type": "array", "items": {"$ref": "#/$defs/span"}, "minItems": 1},
                            "exclude": {"type": "array", "items": {"$ref": "#/$defs/span"}},
                        },
                    },
                    {
                        "type": "object",
                        "required": ["type", "name", "duration", "text"],
                        "properties": {
                            "type": {"const": "card"},
                            "name": {"type": "string"},
                            "duration": {"type": "number", "minimum": 0.5, "maximum": 10},
                            "text": {"type": "string"},
                            "subtitle": {"type": "string"},
                        },
                    },
                ]
            },
        },
        "cuts": {
            "type": "array",
            "description": "seconds removed from every source part, each with its reason",
            "items": {
                "type": "object",
                "required": ["source_in", "source_out", "kind", "why"],
                "properties": {
                    "source_in": {"type": "number"},
                    "source_out": {"type": "number"},
                    "kind": {"enum": list(CUT_KINDS)},
                    "why": {"type": "string"},
                },
            },
        },
        "tighten": {
            "type": "object",
            "properties": {
                "silence": {"type": "boolean"},
                "fillers": {"type": "boolean"},
                "max_gap": {"type": "number"},
            },
        },
        "mascot": {
            "description": '"none" shows the speaker\'s own camera in the bubble',
            "oneOf": [
                {"const": "none"},
                {
                    "type": "object",
                    "properties": {
                        "name": {"type": ["string", "null"]},
                        "parts": {"type": "array", "items": {"type": "string"}},
                        "why": {"type": "string"},
                    },
                },
            ],
        },
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "source_in", "source_out", "hook", "why", "post"],
                "properties": {
                    "name": {"type": "string"},
                    "source_in": {"type": "number"},
                    "source_out": {"type": "number"},
                    "part": {"type": "string"},
                    "hook": {"type": "string", "description": "the first line a viewer hears, word for word"},
                    "why": {"type": "string", "description": "why this one would travel on X"},
                    "post": {"type": "string", "description": "suggested post text"},
                    "vertical": {"type": "boolean"},
                },
            },
        },
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title"],
                "properties": {
                    "title": {"type": "string"},
                    "source_time": {"type": "number"},
                    "part": {"type": "string"},
                    "card": {"type": "string"},
                },
            },
        },
        "thumbnails": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["source_time"],
                "properties": {
                    "source_time": {"type": "number"},
                    "part": {"type": "string"},
                    "text": {"type": "string"},
                    "why": {"type": "string"},
                },
            },
        },
        "youtube": {
            "type": "object",
            "properties": {
                "titles": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
        "tweets": {"type": "array", "items": {"type": "string"}},
        "captions": {"type": "object"},
        "privacy": {"type": "object"},
        "output": {"type": "object"},
        "transcribe": {"type": "object"},
    },
    "$defs": {"span": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}},
}


# ----------------------------------------------------------------------------- the request


def lines(words: Sequence[Word], gap: float = 0.7, max_s: float = 12.0) -> list[dict]:
    """Words grouped into timed lines: a new line after a pause, or after a sentence once long."""
    out: list[dict] = []
    cur: list[Word] = []
    for w in words:
        if cur:
            pause = w.start - cur[-1].end
            long = cur[-1].end - cur[0].start
            sentence_end = cur[-1].text.endswith((".", "?", "!"))
            if pause >= gap or (long >= max_s and sentence_end) or long >= 2 * max_s:
                out.append(_line(cur))
                cur = []
        cur.append(w)
    if cur:
        out.append(_line(cur))
    return out


def _line(ws: Sequence[Word]) -> dict:
    return {"t0": round(ws[0].start, 2), "t1": round(ws[-1].end, 2), "text": " ".join(w.text for w in ws)}


def pauses(words: Sequence[Word], duration: float, min_s: float = 1.5) -> list[tuple[float, float]]:
    """Stretches of at least min_s with no transcribed word (the start and end included)."""
    spoken = normalize((w.start, w.end) for w in words)
    return [(a, b) for a, b in subtract([(0.0, duration)], spoken) if b - a >= min_s]


def screen_changes(frames: Sequence[dict], min_gap: float = 1.0) -> list[float]:
    """Times the screen changed, from the privacy scan's sampled frames (mpdecimate keeps only
    frames that differ from the last kept one), thinned to at most one per min_gap seconds."""
    out: list[float] = []
    for f in sorted(frames, key=lambda f: f["t"]):
        if not out or f["t"] - out[-1] >= min_gap:
            out.append(float(f["t"]))
    return out


def pick_frames(
    changes: Sequence[float], duration: float, most: int = 48, every: float = 60.0
) -> list[float]:
    """Times worth looking at: screen changes, plus one at least every `every` seconds, at most
    `most`, spread out so no stretch of the recording is left unseen."""
    grid = [min(duration, i * every) for i in range(int(duration // every) + 1)]
    cands = sorted({round(t, 2) for t in [*changes, *grid] if 0 <= t < duration})
    if len(cands) <= most:
        return cands
    # Keep the candidate nearest each of `most` evenly spaced instants.
    step = duration / most
    picked: list[float] = []
    for i in range(most):
        target = (i + 0.5) * step
        best = min(cands, key=lambda t: abs(t - target))
        if best not in picked:
            picked.append(best)
    return sorted(picked)


def clock(t: float) -> str:
    t = max(0.0, t)
    m, s = divmod(t, 60)
    return f"{int(m)}:{s:05.2f}"


def _cap_section(takes: Sequence[dict]) -> list[str]:
    shared = [t for t in takes if t.get("shared")]
    if not shared:
        return []
    out = [
        "## Cap's own draft",
        "",
        "Cap's AI already transcribed this recording and wrote a title, a summary and chapters. Start the "
        "chapters, the YouTube description and your clip candidates from them, and improve on them; the "
        "cut times come from the word-level transcript below, never from these. Times are source seconds.",
        "",
    ]
    for t in shared:
        out.append(
            f"### From {clock(float(t.get('offset', 0)))}" + (f": {t['title']}" if t.get("title") else "")
        )
        out.append("")
        if t.get("summary"):
            out += [t["summary"], ""]
        out += [f"- [{c['source_time']:.0f}] {c['title']}" for c in t.get("chapters", [])]
        out.append("")
    return out


def request_markdown(
    *,
    title: str,
    duration: float,
    has_camera: bool,
    mascots: Sequence[str],
    text_lines: Sequence[dict],
    gaps: Sequence[tuple[float, float]],
    changes: Sequence[float],
    frames: Sequence[dict],
    draft_path: str,
    check_cmd: str,
    presenter_line: str | None = None,
    cap_draft: Sequence[dict] = (),
) -> str:
    """The whole request as one Markdown file. `cap_draft`: the shared takes from cap/cap.json
    (title, summary, chapters in source seconds), text already redacted. `frames`: {"t", "file", "text"} (text already
    redacted of anything the privacy rules flag)."""
    mascot_line = (
        ", ".join(f"`{m}`" for m in mascots) if mascots else 'none installed (use `"mascot": "none"`)'
    )
    out = [
        f"# Edit plan request: {title}",
        "",
        f"Request version {REQUEST_VERSION}. You are the editor. Decide the edit of this screen recording and "
        f"write it as JSON to `{draft_path}`, following the schema at the end. Then run `{check_cmd}` and fix "
        "anything it reports until it passes. studio renders from the checked plan; nothing is uploaded or posted.",
        "",
        "## What to decide",
        "",
        "- **Cuts** (`cuts`, each with `kind` and `why`): retakes and false starts (keep the last, cleanest take), "
        "tangents, dead ends, repeated points, long dead air, anything private. Name every cut in source seconds; "
        "a cut that lands inside a word is moved to the word's edge by the check.",
        "- **Structure** (`program`): which source ranges play, in what order; an optional cold-open hook part "
        "reused from later in the recording; title cards only if they help.",
        "- **Chapters**: a title and the source second each starts at (the first at the start of the video).",
        "- **X clips** (`clips`): 2 to 5 self-contained moments, 15 to 90 s each, that make sense with no context. "
        "For each: `source_in`/`source_out`, the `hook` (the first line heard, word for word from the "
        "transcript), `why` it would travel, and a suggested `post`.",
        "- **YouTube**: 3 title options, a description and tags. **Thumbnails**: 2 or 3 frames (`source_time`) "
        "with a short `text` overlay and `why`.",
        presenter_line
        or (
            f'- **Mascot**: which parts it appears on (`mascot.parts`, default all), or `"none"` for the speaker\'s '
            f"own camera throughout. "
            f"{'The camera fills the bubble wherever the mascot is not shown' if has_camera else 'This recording has no camera, so where the mascot is not shown the bubble is empty'}. "
            f"Mascots available: {mascot_line}."
        ),
        "- **Checks for the owner** (`checks`): moments the owner should look at or listen to before posting, "
        "each with `kind` (`listen` for wording or claims to hear, `check` for anything to verify, `privacy` "
        "for something personal on screen that isn't blurred), `source_in`/`source_out` and a one-sentence "
        "`note`. They head the owner's review page; leave them out when nothing needs a second look.",
        "",
        'Keep `tighten` on (it removes short silences and "um"s by itself); your cuts are the editorial ones.',
        "",
        "## The recording",
        "",
        f"- Length: {clock(duration)} ({duration:.1f} s). All times below are source seconds.",
        f"- Camera: {'yes' if has_camera else 'no'}.",
        "",
        *_cap_section(cap_draft),
        "## Transcript",
        "",
        "One line per phrase, `[start–end]`. Pauses of 1.5 s or more are marked between lines.",
        "",
    ]
    gi = 0
    for ln in text_lines:
        while gi < len(gaps) and gaps[gi][1] <= ln["t0"] + 1e-6:
            a, b = gaps[gi]
            out.append(f"  (pause {b - a:.1f} s)")
            gi += 1
        out.append(f"[{ln['t0']:.2f}–{ln['t1']:.2f}] {ln['text']}")
    for a, b in gaps[gi:]:
        out.append(f"  (pause {b - a:.1f} s)")
    out += [
        "",
        "## Screen",
        "",
        f"The screen changed at {len(changes)} moments. By minute: "
        + ", ".join(f"{m}:{n}" for m, n in _per_minute(changes, duration)),
        "",
        "Frames to look at (open the image files to see them), with the text read off the screen: only "
        "lines that weren't on the previous frame, so browser tabs and menus aren't repeated "
        "(private-looking text is masked):",
        "",
    ]
    seen: set[str] = set()
    for f in frames:
        rows = [r.strip() for r in (f.get("text") or "").splitlines() if r.strip()]
        new = [r for r in rows if r not in seen]
        seen = set(rows)
        text = re.sub(r"\s+", " ", " | ".join(new)).strip()
        if len(text) > 500:
            text = text[:500] + "…"
        out.append(
            f"- [{f['t']:.2f}] `{f['file']}` {text or ('(no text)' if not rows else '(same text as before)')}"
        )
    out += [
        "",
        "## Plan schema",
        "",
        "```json",
        json.dumps(PLAN_SCHEMA, indent=1),
        "```",
        "",
    ]
    return "\n".join(out)


def _per_minute(changes: Iterable[float], duration: float) -> list[tuple[int, int]]:
    counts = [0] * (int(duration // 60) + 1)
    for t in changes:
        counts[min(len(counts) - 1, int(t // 60))] += 1
    return list(enumerate(counts))


# ----------------------------------------------------------------------------- the check


def _span(x, where: str, errors: list[str]) -> tuple[float, float] | None:
    if (
        not isinstance(x, (list, tuple))
        or len(x) != 2
        or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in x)
    ):
        errors.append(f"{where}: expected [start, end] in seconds, got {x!r}")
        return None
    return float(x[0]), float(x[1])


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _pair(x) -> bool:
    return isinstance(x, (list, tuple)) and len(x) == 2 and all(_num(v) for v in x)


def _moved(a: float, b: float, na: float, nb: float) -> bool:
    return abs(na - a) > 1e-3 or abs(nb - b) > 1e-3


def _part_name(x) -> bool:
    return isinstance(x, str) and bool(x)


COLOR = re.compile(r"^(#|0x)?[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$|^[a-zA-Z]{3,20}$")
MODES = ("lipsync", "liveportrait")


def _word_at(words: Sequence[Word], t: float) -> Word | None:
    lo, hi = 0, len(words)
    while lo < hi:
        mid = (lo + hi) // 2
        if words[mid].end <= t:
            lo = mid + 1
        else:
            hi = mid
    if lo < len(words) and words[lo].start < t < words[lo].end:
        return words[lo]
    return None


def snap_keep(a: float, b: float, words: Sequence[Word]) -> tuple[float, float]:
    """A kept range never clips a word: an edge inside a word moves out to keep the whole word."""
    wa, wb = _word_at(words, a), _word_at(words, b)
    return (wa.start if wa else a, wb.end if wb else b)


def snap_cut(a: float, b: float, words: Sequence[Word]) -> tuple[float, float]:
    """A cut edge inside a word moves to the nearer edge of that word, so a word is cut whole or
    kept whole."""
    wa, wb = _word_at(words, a), _word_at(words, b)
    if wa:
        a = wa.start if a - wa.start <= wa.end - a else wa.end
    if wb:
        b = wb.start if b - wb.start < wb.end - b else wb.end
    return a, b


def kept_seconds(plan: dict, duration: float) -> list[tuple[float, float]]:
    """Source seconds the program plays (any part), after excludes and cuts, before tightening."""
    cuts = [
        (float(c["source_in"]), float(c["source_out"]))
        for c in plan.get("cuts") or []
        if isinstance(c, dict) and _num(c.get("source_in")) and _num(c.get("source_out"))
    ]
    keep: list[tuple[float, float]] = []
    for p in plan.get("program") or []:
        if not isinstance(p, dict) or p.get("type") != "source":
            continue
        rs = [tuple(r) for r in p.get("ranges") or [] if _pair(r)]
        ex = [tuple(r) for r in p.get("exclude") or [] if _pair(r)]
        keep += subtract(intersect(rs, [(0.0, duration)]), [*ex, *cuts])
    return normalize(keep)


def part_seconds(plan: dict, name: str, duration: float) -> list[tuple[float, float]]:
    one = {**plan, "program": [p for p in plan.get("program") or [] if p.get("name") == name]}
    return kept_seconds(one, duration)


def length(spans: Iterable[Sequence[float]]) -> float:
    return sum(b - a for a, b in spans)


def check_plan(
    plan: object, duration: float, words: Sequence[Word], mascots: Sequence[str] | None = None
) -> tuple[dict, list[str], list[str]]:
    """Validate a plan against the recording. Returns (normalized plan, errors, notes).

    Normalizing: range and cut edges snapped to word edges, ranges clamped to the recording,
    `"mascot": "none"` kept as is (the render shows the camera instead). An empty error list
    means the plan can render.
    """
    errors: list[str] = []
    notes: list[str] = []
    if not isinstance(plan, dict):
        return {}, ["the plan must be a JSON object"], notes
    plan = json.loads(json.dumps(plan))  # a deep copy
    if plan.get("version") != 1:
        errors.append("version: must be 1")
    if not isinstance(plan.get("title", ""), str):
        errors.append("title: must be a string")
    words = sorted(words, key=lambda w: w.start)

    prog = plan.get("program")
    names: set[str] = set()
    if not isinstance(prog, list) or not prog:
        errors.append("program: a non-empty list of parts is required")
        prog = []
    for i, p in enumerate(prog):
        where = f"program[{i}]"
        if not isinstance(p, dict):
            errors.append(f"{where}: must be an object")
            continue
        name = p.get("name")
        if not isinstance(name, str) or not name:
            errors.append(f"{where}: needs a name")
        elif name in names:
            errors.append(f"{where}: name {name!r} is used twice")
        else:
            names.add(name)
        if p.get("type") == "card":
            if not _num(p.get("duration")) or not 0.5 <= p["duration"] <= 10:
                errors.append(f"{where}: a card's duration is 0.5 to 10 seconds")
            if not isinstance(p.get("text"), str) or not p["text"].strip():
                errors.append(f"{where}: a card needs text")
            for key in ("background", "color"):
                if key in p and (not isinstance(p[key], str) or not COLOR.match(p[key])):
                    errors.append(f"{where}.{key}: a colour name or hex like 0x111111")
            continue
        if p.get("type") != "source":
            errors.append(f"{where}: type is 'source' or 'card'")
            continue
        for key in ("ranges", "exclude"):
            spans = p.get(key, [] if key == "exclude" else None)
            if not isinstance(spans, list) or (key == "ranges" and not spans):
                errors.append(
                    f"{where}.{key}: a list of [start, end] is required"
                    if key == "ranges"
                    else f"{where}.exclude: must be a list"
                )
                continue
            fixed = []
            for j, r in enumerate(spans):
                s = _span(r, f"{where}.{key}[{j}]", errors)
                if s is None:
                    continue
                a, b = s
                if a < 0 or b > duration + EDGE_TOLERANCE or b <= a:
                    errors.append(
                        f"{where}.{key}[{j}]: [{a}, {b}] is not inside the recording (0 to {duration:.2f})"
                    )
                    continue
                b = min(b, duration)
                na, nb = snap_keep(a, b, words) if key == "ranges" else snap_cut(a, b, words)
                if _moved(a, b, na, nb):
                    notes.append(
                        f"{where}.{key}[{j}]: moved [{a:.2f}, {b:.2f}] to word edges [{na:.2f}, {nb:.2f}]"
                    )
                fixed.append([round(na, 3), round(nb, 3)])
            p[key] = fixed

    cuts = plan.get("cuts", [])
    if not isinstance(cuts, list):
        errors.append("cuts: must be a list")
        cuts = []
    fixed_cuts = []
    for j, c in enumerate(cuts):
        where = f"cuts[{j}]"
        if not isinstance(c, dict) or not _num(c.get("source_in")) or not _num(c.get("source_out")):
            errors.append(f"{where}: needs source_in and source_out in seconds")
            continue
        a, b = float(c["source_in"]), float(c["source_out"])
        if a < 0 or b <= a or a >= duration:
            errors.append(f"{where}: [{a}, {b}] is not inside the recording")
            continue
        if c.get("kind") not in CUT_KINDS:
            errors.append(f"{where}: kind is one of {', '.join(CUT_KINDS)}")
        if not isinstance(c.get("why"), str) or not c["why"].strip():
            errors.append(f"{where}: say why")
        na, nb = snap_cut(a, min(b, duration), words)
        if _moved(a, b, na, nb):
            notes.append(f"{where}: moved [{a:.2f}, {b:.2f}] to word edges [{na:.2f}, {nb:.2f}]")
        fixed_cuts.append({**c, "source_in": round(na, 3), "source_out": round(nb, 3)})
    if "cuts" in plan:
        plan["cuts"] = fixed_cuts

    if errors:  # times below are checked against the kept seconds, which need a sound program
        return plan, errors, notes
    kept = kept_seconds(plan, duration)
    if length(kept) < 1.0:
        errors.append("program: keeps less than a second of the recording")

    def in_cut(item: dict, part: str | None, where: str) -> None:
        """A moment must be in the kept seconds; one that falls just short of them (a cut edge
        moved to a word edge) moves forward to the next kept second."""
        t = float(item["source_time"])
        if part is not None and (not _part_name(part) or part not in names):
            errors.append(f"{where}: part {part!r} is not in the program")
            return
        spans = part_seconds(plan, part, duration) if part else kept
        if any(a - 0.05 <= t <= b + 0.05 for a, b in spans):
            return
        nxt = min((a for a, _b in spans if a > t), default=None)
        if nxt is not None and nxt - t <= SNAP_FORWARD_S:
            item["source_time"] = round(nxt, 3)
            notes.append(f"{where}: {t:.2f} was cut; moved to {nxt:.2f}, the next kept second")
            return
        errors.append(f"{where}: {t:.2f} is not in the kept seconds{f' of {part!r}' if part else ''}")

    for j, c in enumerate(plan.get("clips") or []):
        where = f"clips[{j}]"
        if not isinstance(c, dict) or not _num(c.get("source_in")) or not _num(c.get("source_out")):
            errors.append(f"{where}: needs source_in and source_out")
            continue
        if not isinstance(c.get("name"), str) or not c["name"].strip():
            errors.append(f"{where}: needs a name")
        a, b = snap_keep(float(c["source_in"]), float(c["source_out"]), words)
        c["source_in"], c["source_out"] = round(a, 3), round(b, 3)
        if not CLIP_MIN_S <= b - a <= CLIP_MAX_S:
            errors.append(f"{where}: {b - a:.1f} s long; clips are {CLIP_MIN_S:.0f} to {CLIP_MAX_S:.0f} s")
            continue
        part = c.get("part")
        if part is not None and (not _part_name(part) or part not in names):
            errors.append(f"{where}: part {part!r} is not in the program")
            continue
        spans = part_seconds(plan, part, duration) if part else kept
        share = length(intersect([(a, b)], spans)) / (b - a)
        if share < 0.8:
            errors.append(f"{where}: only {share:.0%} of it is in the cut; move it or keep those seconds")
        for key in ("hook", "why", "post"):
            if not isinstance(c.get(key), str) or not c[key].strip():
                notes.append(f"{where}: no {key}")

    chapters = plan.get("chapters") or []
    cards = {p["name"] for p in prog if isinstance(p, dict) and p.get("type") == "card"}
    for j, ch in enumerate(chapters):
        where = f"chapters[{j}]"
        if not isinstance(ch, dict) or not isinstance(ch.get("title"), str) or not ch["title"].strip():
            errors.append(f"{where}: needs a title")
            continue
        if ch.get("card") is not None:
            if not _part_name(ch["card"]) or ch["card"] not in cards:
                errors.append(f"{where}: card {ch['card']!r} is not in the program")
        elif not _num(ch.get("source_time")):
            errors.append(f"{where}: needs source_time (or card)")
        else:
            in_cut(ch, ch.get("part"), where)
    if duration > 600 and len(chapters) < 3:
        notes.append("chapters: fewer than 3 for a video over 10 minutes")

    for j, t in enumerate(plan.get("thumbnails") or []):
        where = f"thumbnails[{j}]"
        if not isinstance(t, dict) or not _num(t.get("source_time")):
            errors.append(f"{where}: needs source_time")
            continue
        in_cut(t, t.get("part"), where)

    m = plan.get("mascot")
    if m is not None and m != "none":
        if not isinstance(m, dict):
            errors.append('mascot: an object, or "none"')
        else:
            if m.get("name") and mascots is not None and m["name"] not in mascots:
                errors.append(
                    f"mascot.name: {m['name']!r} is not installed ({', '.join(mascots) or 'none are'})"
                )
            parts = m.get("parts") or []
            if not isinstance(parts, list):
                errors.append("mascot.parts: a list of part names")
                parts = []
            for part in parts:
                if not _part_name(part) or part not in names:
                    errors.append(f"mascot.parts: {part!r} is not in the program")
            if m.get("mode") is not None and m["mode"] not in MODES:
                errors.append(f"mascot.mode: one of {', '.join(MODES)}")
            levers = {k: m.get(f"mouth_{k}") for k in ("set", "range", "hold", "fade")}
            try:
                lipsync.mouth_look(m.get("mouth_style"), levers | {"bob": m.get("bob_px")})
            except ValueError as e:
                errors.append(f"mascot: {e}")

    out = plan.get("output")
    if out is not None:
        f = out.get("file") if isinstance(out, dict) else None
        if not isinstance(out, dict) or (
            f is not None
            and (
                not isinstance(f, str) or not re.fullmatch(r"[\w.-]+\.(mp4|mov|m4v)", f) or f.startswith(".")
            )
        ):
            errors.append("output.file: a plain file name like video.mp4 (no folders)")

    yt = plan.get("youtube")
    if yt is not None:
        if not isinstance(yt, dict):
            errors.append("youtube: must be an object")
        elif any(not isinstance(t, str) for t in yt.get("titles") or []):
            errors.append("youtube.titles: a list of strings")
    for key in ("tweets",):
        if key in plan and (not isinstance(plan[key], list)):
            errors.append(f"{key}: must be a list")
    if "checks" in plan:
        from .decisions import normalize_check

        if not isinstance(plan["checks"], list):
            errors.append("checks: must be a list")
        else:
            fixed = []
            for j, c in enumerate(plan["checks"]):
                n, why = normalize_check(c, duration)
                if n is None:
                    errors.append(f"checks[{j}]: {why}")
                else:
                    fixed.append(n)
            plan["checks"] = fixed
    return plan, errors, notes


# ----------------------------------------------------------------------------- comparing two plans


def compare(a: dict, b: dict, duration: float, words: Sequence[Word] = ()) -> dict:
    """What two plans keep and cut, and how their clip picks line up. Seconds are source seconds,
    before tightening (both plans tighten the same way)."""
    ka, kb = kept_seconds(a, duration), kept_seconds(b, duration)
    both = intersect(ka, kb)
    only_a, only_b = subtract(ka, kb), subtract(kb, ka)

    def said(spans: Sequence[tuple[float, float]]) -> int:
        return sum(1 for w in words if any(s <= (w.start + w.end) / 2 < e for s, e in spans))

    def clips(p: dict) -> list[dict]:
        return [c for c in p.get("clips") or [] if isinstance(c, dict) and _num(c.get("source_in"))]

    pairs = []
    for ca in clips(a):
        sa = (ca["source_in"], ca["source_out"])
        best, best_iou = None, 0.0
        for cb in clips(b):
            sb = (cb["source_in"], cb["source_out"])
            inter = length(intersect([sa], [sb]))
            iou = inter / (length([sa]) + length([sb]) - inter) if inter else 0.0
            if iou > best_iou:
                best, best_iou = cb, iou
        pairs.append(
            {"a": ca.get("name"), "b": best.get("name") if best else None, "overlap": round(best_iou, 2)}
        )
    return {
        "kept_a": round(length(ka), 1),
        "kept_b": round(length(kb), 1),
        "kept_both": round(length(both), 1),
        "only_a": [(round(x, 2), round(y, 2)) for x, y in only_a if y - x >= 1.0],
        "only_b": [(round(x, 2), round(y, 2)) for x, y in only_b if y - x >= 1.0],
        "words_a": said(ka),
        "words_b": said(kb),
        "words_both": said(both),
        "agreement": round(length(both) / max(1e-9, length(normalize([*ka, *kb]))), 3),
        "clips": pairs,
        "clips_b_unmatched": [
            cb.get("name") for cb in clips(b) if cb.get("name") not in {pr["b"] for pr in pairs if pr["b"]}
        ],
        "clips_a": len(clips(a)),
        "clips_b": len(clips(b)),
    }


def compare_text(c: dict, a_name: str, b_name: str, lines_by_time=None, min_s: float = 3.0) -> str:
    """The comparison as text. Stretches shorter than min_s (mostly pauses one plan trimmed by
    hand and the other leaves to tightening) are counted, not listed."""

    def stretches(spans: list) -> list[str]:
        long = [(x, y) for x, y in spans if y - x >= min_s]
        short = [(x, y) for x, y in spans if y - x < min_s]
        rows = [
            f"  {clock(x)}–{clock(y)} ({y - x:.0f} s)" + (f"  {lines_by_time(x, y)}" if lines_by_time else "")
            for x, y in long
        ]
        if short:
            rows.append(f"  + {len(short)} shorter stretches, {length(short):.0f} s in all")
        return rows or ["  nothing"]

    out = [
        f"Kept (before tightening): {a_name} {c['kept_a']:.0f} s, {b_name} {c['kept_b']:.0f} s, both {c['kept_both']:.0f} s"
        f" (agreement {c['agreement']:.0%})",
        f"Words kept: {a_name} {c['words_a']}, {b_name} {c['words_b']}, both {c['words_both']}",
        "",
        f"Kept only by {a_name} ({length(c['only_a']):.0f} s):",
        *stretches(c["only_a"]),
        "",
        f"Kept only by {b_name} ({length(c['only_b']):.0f} s):",
        *stretches(c["only_b"]),
        "",
        f"Clips: {a_name} {c['clips_a']}, {b_name} {c['clips_b']}",
    ]
    out += [f"  {p['a']} ~ {p['b'] or '(no match)'} (overlap {p['overlap']:.0%})" for p in c["clips"]]
    out += [f"  (no match) ~ {name}" for name in c.get("clips_b_unmatched") or []]
    return "\n".join(out)
