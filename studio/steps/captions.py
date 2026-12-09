"""captions: SRT for upload and ASS for burning in, timed to the finished video."""

from __future__ import annotations

from ..subtitles import cues, to_ass, to_srt
from ..timeline import program_words, words_from_whisper
from ..workdir import Work, read_json
from . import Step, register


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    words = program_words(tl, words_from_whisper(read_json(w / "transcript" / "words.json")))
    cs = cues(words)
    out = w / "captions"
    out.mkdir(parents=True, exist_ok=True)
    (out / "program.srt").write_text(to_srt(cs))
    (out / "program.ass").write_text(to_ass(cs))


register(
    Step(
        name="captions",
        summary="write captions (SRT and ASS) timed to the cut",
        run=_run,
        inputs=lambda w: [w / "cut" / "timeline.json", w / "transcript" / "words.json"],
        outputs=lambda w: [w / "captions" / "program.srt", w / "captions" / "program.ass"],
    )
)
