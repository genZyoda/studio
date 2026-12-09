"""Caption cues from word timings, written as SRT (sidecar) or ASS (burned in)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .timeline import Word


@dataclass
class Cue:
    start: float
    end: float
    text: str


def cues(
    words: Sequence[Word], max_chars: int = 42, max_dur: float = 3.2, gap_break: float = 0.6
) -> list[Cue]:
    out: list[Cue] = []
    cur: list[Word] = []

    def flush():
        if cur:
            text = " ".join(w.text.strip() for w in cur).strip()
            out.append(Cue(cur[0].start, cur[-1].end, text))
            cur.clear()

    for w in words:
        if cur:
            text_len = len(" ".join(x.text.strip() for x in cur)) + 1 + len(w.text.strip())
            if w.start - cur[-1].end > gap_break or text_len > max_chars or w.end - cur[0].start > max_dur:
                flush()
        cur.append(w)
        if w.text.strip().endswith((".", "?", "!")) and w.end - cur[0].start > 1.0:
            flush()
    flush()
    # Hold each cue until the next starts (up to 0.5 s) so captions don't flicker.
    for a, b in zip(out, out[1:], strict=False):
        a.end = min(max(a.end, min(b.start, a.end + 0.5)), b.start)
    return out


def corrected(cs: list[Cue], replace: dict[str, str] | None) -> list[Cue]:
    """Fix names the transcriber gets wrong: {"cloud code": "Claude Code", ...}.

    Whole words, case-insensitive, longest first. A phrase split across two cues isn't fixed.
    """
    if not replace:
        return cs
    import re

    # One pass with every key as an alternative (longest first), so a fix is never rewritten by
    # a later one.
    lower = {k.lower(): v for k, v in replace.items() if k.strip()}
    if not lower:
        return cs
    keys = sorted(lower, key=len, reverse=True)
    pat = re.compile(r"(?<![\w-])(" + "|".join(re.escape(k) for k in keys) + r")(?![\w-])", re.I)
    for c in cs:
        c.text = pat.sub(lambda m: lower[m.group(1).lower()], c.text)
    return cs


def _ts(t: float, sep: str = ",") -> str:
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def to_srt(cs: Sequence[Cue]) -> str:
    return "".join(f"{i}\n{_ts(c.start)} --> {_ts(c.end)}\n{c.text}\n\n" for i, c in enumerate(cs, 1))


def _ass_ts(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def to_ass(
    cs: Sequence[Cue],
    width: int = 1920,
    height: int = 1080,
    font_size: int | None = None,
    margin_v: int | None = None,
    offset: float = 0.0,
) -> str:
    fs = font_size or round(height * 0.05)
    mv = margin_v if margin_v is not None else round(height * 0.06)
    head = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        f"Style: Default,Helvetica,{fs},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,"
        f"{max(2, fs // 12)},1,2,{round(width * 0.08)},{round(width * 0.08)},{mv},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for c in cs:
        a, b = c.start - offset, c.end - offset
        if b <= 0:
            continue
        text = c.text.replace("{", "(").replace("}", ")").replace("\n", " ")
        lines.append(f"Dialogue: 0,{_ass_ts(a)},{_ass_ts(b)},Default,,0,0,0,,{text}\n")
    return head + "".join(lines)
