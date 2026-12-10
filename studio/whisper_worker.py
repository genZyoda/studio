"""Run by the Whisper Python (a venv with a Whisper backend), not by studio itself.

    python whisper_worker.py AUDIO.wav OUT.json MODEL LANGUAGE

Loads the model once, transcribes with word timestamps and writes Whisper's JSON:
{"text", "language", "model", "segments": [{"start", "end", "text", "words": [{"start", "end", "word"}]}]}.

Backends, picked automatically (STUDIO_WHISPER_BACKEND=mlx|faster forces one):
- mlx_whisper: Apple silicon (Metal);
- faster_whisper: everywhere else (CPU, or CUDA when available). An `mlx-community/whisper-<size>`
  model name is mapped to faster-whisper's `<size>`.

Kept dependency-free apart from the backend so it runs in any venv that has one.
"""

import importlib.util
import json
import os
import sys


def backend() -> str:
    forced = os.environ.get("STUDIO_WHISPER_BACKEND")
    if forced in ("mlx", "faster"):
        return forced
    if importlib.util.find_spec("mlx_whisper"):
        return "mlx"
    if importlib.util.find_spec("faster_whisper"):
        return "faster"
    raise SystemExit(
        "no Whisper backend in this Python: pip install mlx-whisper (Apple silicon) or faster-whisper"
    )


def faster_model_name(model: str) -> str:
    """mlx-community/whisper-large-v3-turbo -> large-v3-turbo; other names pass through."""
    if model.startswith("mlx-community/whisper-"):
        return model.removeprefix("mlx-community/whisper-").removesuffix("-mlx")
    return model


def transcribe_mlx(audio: str, model: str, language: str) -> dict:
    import mlx_whisper

    result = mlx_whisper.transcribe(
        audio,
        path_or_hf_repo=model,
        language=None if language == "auto" else language,
        word_timestamps=True,
        condition_on_previous_text=False,
        temperature=0.0,
        verbose=False,
    )
    return {
        "text": result.get("text", ""),
        "language": result.get("language"),
        "segments": [
            {
                "start": s["start"],
                "end": s["end"],
                "text": s["text"],
                "words": [
                    {"start": w["start"], "end": w["end"], "word": w["word"]} for w in s.get("words", [])
                ],
            }
            for s in result.get("segments", [])
        ],
    }


def transcribe_faster(audio: str, model: str, language: str) -> dict:
    from faster_whisper import WhisperModel

    m = WhisperModel(faster_model_name(model), device="auto", compute_type="default")
    segments, info = m.transcribe(
        audio,
        language=None if language == "auto" else language,
        word_timestamps=True,
        condition_on_previous_text=False,
        temperature=0.0,
    )
    segs = [
        {
            "start": s.start,
            "end": s.end,
            "text": s.text,
            "words": [{"start": w.start, "end": w.end, "word": w.word} for w in (s.words or [])],
        }
        for s in segments
    ]
    return {"text": "".join(s["text"] for s in segs), "language": info.language, "segments": segs}


def main() -> None:
    audio, out, model, language = sys.argv[1:5]
    run = transcribe_mlx if backend() == "mlx" else transcribe_faster
    result = run(audio, model, language)
    doc = {
        "text": result["text"],
        "language": result["language"],
        "model": model,
        "segments": result["segments"],
    }
    tmp = out + ".part"
    with open(tmp, "w") as fh:
        json.dump(doc, fh)
    os.replace(tmp, out)


if __name__ == "__main__":
    main()
