"""silence: find where someone is speaking, with auto-editor (audio loudness), on the audio only."""

from __future__ import annotations

import json

from .. import config, heavy
from ..workdir import Work, write_json
from . import Step, register


def _params(w: Work) -> dict:
    t = w.plan.get("tighten", {})
    return {"threshold": t.get("threshold", 0.04), "margin": t.get("margin", 0.2)}


def _run(w: Work) -> None:
    ae = config.tools().auto_editor
    if not ae:
        raise SystemExit("silence needs auto-editor (brew install auto-editor, or pip install auto-editor)")
    p = _params(w)
    raw = w / "cut" / "auto-editor.json"
    raw.parent.mkdir(parents=True, exist_ok=True)
    heavy.run(
        [
            ae,
            str(w / "audio" / "mic48k.wav"),
            "--edit",
            f"audio:threshold={p['threshold']}",
            "--margin",
            f"{p['margin']}s",
            "--export",
            "v1",
            "-o",
            str(raw),
            "--no-open",
            "--quiet",
        ],
        w.log("silence"),
    )
    doc = json.loads(raw.read_text())
    num, _, den = str(doc.get("timebase", "30/1")).partition("/")
    tb = float(num) / float(den or 1)
    speech = [[a / tb, b / tb] for a, b, speed in doc["chunks"] if float(speed) < 9999]
    write_json(w / "cut" / "speech.json", {"source": "auto-editor", **p, "speech": speech})


register(
    Step(
        name="silence",
        summary="detect speech vs. dead air with auto-editor",
        run=_run,
        inputs=lambda w: [w / "audio" / "mic48k.wav"],
        outputs=lambda w: [w / "cut" / "speech.json"],
        params=_params,
        heavy=True,
        need_gb=1.5,
    )
)
