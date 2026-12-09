"""audio: assemble the program's audio from the mic, sample-exact, and measure its loudness.

Streams through Python's wave module in blocks of a few seconds, so memory stays small however
long a segment is.
Each joint gets a 5 ms fade so cuts never click. Cards are silence.
"""

from __future__ import annotations

import array
import json
import re
import subprocess
import wave

from .. import media
from ..timeline import QUANTUM
from ..workdir import Work, read_json, write_json
from . import Step, register

FADE_S = 0.005
BLOCK_S = 5.0


def _copy_faded(src: wave.Wave_read, out: wave.Wave_write, a: int, n: int, total: int, fade: int, block: int):
    """Copy n frames from position a, faded in and out over `fade` frames, a block at a time."""
    fade = min(fade, n // 2)
    src.setpos(min(a, total))
    done = 0
    while done < n:
        k = min(block, n - done)
        data = array.array("h", src.readframes(k))
        if len(data) < k:
            data.extend([0] * (k - len(data)))
        for i in range(done, min(done + k, fade)):  # fade in: only the segment's first frames
            data[i - done] = int(data[i - done] * (i / fade))
        for i in range(max(done, n - fade), done + k):  # fade out: only its last frames
            data[i - done] = int(data[i - done] * ((n - 1 - i) / fade))
        out.writeframes(data.tobytes())
        done += k


def assemble(src_wav, out_wav, timeline: dict) -> float:
    with wave.open(str(src_wav), "rb") as src, wave.open(str(out_wav), "wb") as out:
        if src.getsampwidth() != 2 or src.getnchannels() != 1:
            raise SystemExit("audio: expected 16-bit mono WAV from prep-audio")
        sr = src.getframerate()
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sr)
        total = src.getnframes()
        q = round(QUANTUM * sr)
        written = 0
        for item in timeline["items"]:
            if item["type"] == "card":
                n = round(item["duration"] / QUANTUM) * q
                out.writeframes(b"\x00\x00" * n)
                written += n
                continue
            for s in item["segments"]:
                a = round(s["src_start"] / QUANTUM) * q
                b = round(s["src_end"] / QUANTUM) * q
                n = b - a
                _copy_faded(src, out, a, n, total, int(FADE_S * sr), int(BLOCK_S * sr))
                written += n
        return written / sr


def measure_loudness(path) -> dict:
    cmd = media.ff(
        "-v",
        "info",
        "-i",
        str(path),
        "-af",
        "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    )
    err = subprocess.run(cmd, capture_output=True, text=True).stderr
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    return json.loads(m.group(0)) if m else {}


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    out = w / "audio" / "program.wav"
    tmp = out.with_suffix(".part.wav")
    secs = assemble(w / "audio" / "mic48k.wav", tmp, tl)
    tmp.replace(out)
    loud = measure_loudness(out)
    write_json(
        w / "audio" / "loudness.json", {"seconds": round(secs, 3), "target_lufs": -14, "measured": loud}
    )


register(
    Step(
        name="audio",
        summary="assemble the program audio and measure loudness",
        run=_run,
        inputs=lambda w: [w / "audio" / "mic48k.wav", w / "cut" / "timeline.json"],
        outputs=lambda w: [w / "audio" / "program.wav", w / "audio" / "loudness.json"],
    )
)
