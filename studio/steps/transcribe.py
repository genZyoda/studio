"""transcribe: word-timed transcript with Whisper (mlx_whisper on Apple silicon, faster-whisper
elsewhere; see whisper_worker.py), run once and cached."""

from __future__ import annotations

from pathlib import Path

from .. import config, heavy
from ..workdir import Work
from . import Step, register

WORKER = Path(__file__).resolve().parent.parent / "whisper_worker.py"
DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"


def _params(w: Work) -> dict:
    t = w.plan.get("transcribe", {})
    return {"model": t.get("model", DEFAULT_MODEL), "language": t.get("language", "en")}


def _run(w: Work) -> None:
    py = config.tools().whisper_python
    if not py:
        raise SystemExit(
            "transcribe needs a Python with a Whisper backend: pip install -e '.[whisper]' "
            "(mlx-whisper on Apple silicon, faster-whisper elsewhere), or set STUDIO_WHISPER_PYTHON"
        )
    p = _params(w)
    out = w / "transcript" / "words.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    heavy.run(
        [py, str(WORKER), str(w / "audio" / "mic16k.wav"), str(out), p["model"], p["language"]],
        w.log("transcribe"),
    )


register(
    Step(
        name="transcribe",
        summary="transcribe the microphone with Whisper (word timestamps)",
        run=_run,
        inputs=lambda w: [w / "audio" / "mic16k.wav"],
        outputs=lambda w: [w / "transcript" / "words.json"],
        params=_params,
        heavy=True,
        need_gb=7.0,
    )
)
