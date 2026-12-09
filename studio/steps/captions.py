"""captions: SRT for upload and ASS for burning in, timed to the finished video.

The SRT is also copied next to the video (out/<name>.srt), here rather than in render, so a
caption fix doesn't re-render the video.
"""

from __future__ import annotations

from ..subtitles import corrected, cues, to_ass, to_srt
from ..timeline import program_words, words_from_whisper
from ..workdir import Work, read_json
from . import Step, register


def replacements(w: Work) -> dict[str, str]:
    return dict((w.plan.get("captions") or {}).get("replace") or {})


def _sidecar(w: Work):
    from .render import _settings as render_settings

    return w / "out" / (render_settings(w)["file"].rsplit(".", 1)[0] + ".srt")


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    words = program_words(tl, words_from_whisper(read_json(w / "transcript" / "words.json")))
    cs = corrected(cues(words), replacements(w))
    out = w / "captions"
    out.mkdir(parents=True, exist_ok=True)
    srt = to_srt(cs)
    (out / "program.srt").write_text(srt)
    (out / "program.ass").write_text(to_ass(cs))
    side = _sidecar(w)
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(srt)


register(
    Step(
        name="captions",
        summary="write captions (SRT and ASS) timed to the cut",
        run=_run,
        inputs=lambda w: [w / "cut" / "timeline.json", w / "transcript" / "words.json"],
        outputs=lambda w: [w / "captions" / "program.srt", w / "captions" / "program.ass", _sidecar(w)],
        params=lambda w: {"replace": replacements(w), "out": _sidecar(w).name},
    )
)
