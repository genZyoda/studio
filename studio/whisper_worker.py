"""Run by the Whisper Python (a venv with mlx_whisper), not by studio itself.

    python whisper_worker.py AUDIO.wav OUT.json MODEL LANGUAGE

Loads the model once, transcribes with word timestamps and writes Whisper's JSON.
Kept dependency-free apart from mlx_whisper so it runs in any venv that has it.
"""

import json
import os
import sys

import mlx_whisper

audio, out, model, language = sys.argv[1:5]
result = mlx_whisper.transcribe(
    audio,
    path_or_hf_repo=model,
    language=None if language == "auto" else language,
    word_timestamps=True,
    condition_on_previous_text=False,
    temperature=0.0,
    verbose=False,
)
doc = {
    "text": result.get("text", ""),
    "language": result.get("language"),
    "model": model,
    "segments": [
        {
            "start": s["start"],
            "end": s["end"],
            "text": s["text"],
            "words": [{"start": w["start"], "end": w["end"], "word": w["word"]} for w in s.get("words", [])],
        }
        for s in result.get("segments", [])
    ],
}
tmp = out + ".part"
with open(tmp, "w") as fh:
    json.dump(doc, fh)
os.replace(tmp, out)
