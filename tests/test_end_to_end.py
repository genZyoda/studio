"""Run the real steps on a generated recording (ffmpeg, auto-editor and macOS OCR when present).

Transcription and the mascot are left out (they need large models); a synthetic transcript
stands in for Whisper.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess

import pytest

from studio import config, steps
from studio.steps.prep import describe_files, init_work
from studio.workdir import Work, read_json, write_json

from .conftest import FAKE_EMAIL, FAKE_KEY, fake_words

HAS_OCR = importlib.util.find_spec("ocrmac") is not None


def _has_videotoolbox() -> bool:
    try:
        out = subprocess.run(
            [config.tools().ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True
        )
    except (OSError, SystemExit):
        return False
    return "h264_videotoolbox" in out.stdout


def _plan(dur: float) -> dict:
    return {
        "version": 1,
        "title": "Synthetic test",
        "program": [
            {"type": "source", "name": "hook", "ranges": [[9, 11]]},
            {
                "type": "card",
                "name": "title",
                "duration": 1.0,
                "text": "Test title",
                "subtitle": "a subtitle",
            },
            {"type": "source", "name": "body", "ranges": [[0, dur]]},
        ],
        "tighten": {"silence": True, "fillers": True},
        "captions": {"burn": True},
        "privacy": {"skip": not HAS_OCR},
        "clips": [{"name": "Queue", "source_in": 5, "source_out": 7.5, "part": "body", "post": "a post"}],
        "chapters": [
            {"title": "Intro", "source_time": 9, "part": "hook"},
            {"title": "Body", "source_time": 1, "part": "body"},
        ],
        "youtube": {"titles": ["A", "B"], "description": "desc", "tags": ["x"]},
        "tweets": ["draft one"],
    }


def test_make_end_to_end(recording, studio_root):
    if not config.tools().auto_editor:
        pytest.skip("auto-editor not installed")
    if not _has_videotoolbox():
        pytest.skip("needs ffmpeg with VideoToolbox (macOS)")
    w = Work(studio_root / "synthetic")
    init_work(w, describe_files(recording["screen"], recording["camera"], recording["mic"], name="synthetic"))
    write_json(w / "plan" / "edit.json", _plan(w.source["duration"]))
    fake_words(w / "transcript" / "words.json")
    # Stand-in for Whisper: mark transcribe done for this input so it is skipped.
    steps.run_step(w, "prep-audio")
    st, fp = steps.state(w, "transcribe")
    w.mark_done("transcribe", fp, [w / "transcript" / "words.json"], {})

    for name in ["silence", "timeline", "audio", "captions"]:
        steps.run_step(w, name)
    if HAS_OCR:
        steps.run_step(w, "privacy-scan")
        steps.run_step(w, "privacy-report")
    for name in ["render", "clips", "thumbnails", "kit"]:
        steps.run_step(w, name)

    tl = read_json(w / "cut" / "timeline.json")
    # Silence between the bursts is gone; the hook and the card come first.
    assert 6.0 < tl["duration"] < 10.5, tl["duration"]
    assert [i["name"] for i in tl["items"]] == ["hook", "title", "body"]

    from studio import media

    out = w / "out" / "video.mp4"
    assert abs(media.duration(out) - tl["duration"]) < 0.1
    assert (w / "out" / "video.srt").read_text().strip()
    assert json.loads((w / "clips" / "clips.json").read_text())["clips"][0]["files"] == [
        "queue-16x9.mp4",
        "queue-9x16.mp4",
    ]
    kit = (w / "kit" / "upload-kit.md").read_text()
    assert "0:00 Intro" in kit and "draft one" in kit

    if HAS_OCR:
        flags = read_json(w / "privacy" / "flags.json")["flags"]
        kinds = {f["kind"] for f in flags}
        assert {"secret", "email"} <= kinds, flags
        for f in flags:
            assert f["t0"] < 4.5 and f["t1"] > 7.5, f  # covers the whole time the text is on screen
        # Secret values are never written to disk.
        for p in (w / "privacy").rglob("*"):
            if p.suffix in (".json", ".jsonl", ".html"):
                text = p.read_text()
                assert FAKE_KEY not in text and FAKE_EMAIL not in text, p
        assert read_json(w / "render" / "render.json")["blur_regions"] >= 2

    # Everything is done now: a second pass runs nothing.
    for name in steps.ORDER:
        assert steps.state(w, name)[0] in ("done", "skipped"), name

    # A privacy decision only makes render (and what reads its output) stale.
    if HAS_OCR:
        fid = read_json(w / "privacy" / "flags.json")["flags"][0]["id"]
        write_json(w / "privacy" / "decisions.json", {"version": 1, "flags": {fid: "keep"}})
        assert steps.state(w, "render")[0] == "stale"
        assert steps.state(w, "timeline")[0] == "done"
        assert steps.state(w, "privacy-scan")[0] == "done"


def test_heavy_lock_is_exclusive(studio_root, monkeypatch):
    import fcntl

    from studio import heavy

    monkeypatch.setattr(heavy, "other_heavy_processes", lambda: [])  # the lock, not the machine

    with heavy.heavy_slot("one", 0.0):
        with open(config.lock_path(), "a+") as fh, pytest.raises(BlockingIOError):
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_stopping_a_step_stops_its_tool(studio_root, tmp_path):
    """A SIGTERM'd step must not leave its tool running outside the lock."""
    import signal
    import subprocess
    import sys
    import time

    marker = tmp_path / "child.pid"
    code = (
        "import sys; from pathlib import Path; from studio import heavy; heavy.exit_on_sigterm();"
        f"heavy.run([sys.executable, '-c', \"import os,time; open({str(marker)!r},'w').write(str(os.getpid()));"
        f' time.sleep(60)"], Path({str(tmp_path / "log.txt")!r}))'
    )
    proc = subprocess.Popen([sys.executable, "-c", code])
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.1)
    child = int(marker.read_text())
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=30)
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_no_tmp_paths_in_defaults(monkeypatch):
    monkeypatch.delenv("STUDIO_ROOT", raising=False)
    monkeypatch.delenv("STUDIO_LOCK", raising=False)
    assert "/tmp" not in str(config.studio_root())
    assert "/tmp" not in str(config.lock_path())
    assert shutil.which("python3")
