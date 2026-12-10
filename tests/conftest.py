"""Synthetic fixtures only: generated test patterns, tones and made-up text. Never real recordings."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from studio import config

FFMPEG = (
    config.tools().ffmpeg
    if shutil.which("ffmpeg") or Path("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg").exists()
    else None
)

# Made-up values, assembled at runtime so no scanner mistakes the source for a real secret.
FAKE_KEY = "sk-" + "studioTEST" + "0123456789abcdefXYZ"
FAKE_EMAIL = "someone" + "@" + "example.com"


def _ff(*args: str) -> None:
    subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-y", "-v", "error", *args], check=True)


@pytest.fixture(scope="session")
def recording(tmp_path_factory) -> dict:
    """A 12 s fake recording: a screen that shows a fake key and email from 4 s to 8 s, a camera
    test pattern, and a mic with speech-like tone bursts separated by silence."""
    if not FFMPEG:
        pytest.skip("ffmpeg not available")
    d = tmp_path_factory.mktemp("rec")
    font = next(
        (
            p
            for p in (
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            )
            if Path(p).exists()
        ),
        None,
    )
    if not font:
        pytest.skip("no font for drawtext")
    (d / "key.txt").write_text(f"api_key={FAKE_KEY}")
    (d / "mail.txt").write_text(f"Contact {FAKE_EMAIL}")
    (d / "plain.txt").write_text("Weekly review of the queue")
    draw = lambda tf, y, en: (  # noqa: E731
        f"drawtext=fontfile={font}:textfile={tf}:fontsize=34:fontcolor=black:x=80:y={y}:enable='{en}'"
    )
    vf = ",".join(
        [
            draw(d / "plain.txt", 120, "1"),
            draw(d / "key.txt", 300, "between(t,4,8)"),
            draw(d / "mail.txt", 420, "between(t,4,8)"),
        ]
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=white:s=1280x720:r=60:d=12",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(d / "display.mp4"),
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=640x360:r=30:d=12",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(d / "camera.mp4"),
    )
    vol = "if(between(t,1,3)+between(t,5,7)+between(t,9,11),0.6,0)"
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=f=220:d=12",
        "-af",
        f"volume='{vol}':eval=frame",
        "-ac",
        "1",
        "-ar",
        "48000",
        str(d / "mic.wav"),
    )
    return {"dir": d, "screen": d / "display.mp4", "camera": d / "camera.mp4", "mic": d / "mic.wav"}


@pytest.fixture
def studio_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "studio"
    monkeypatch.setenv("STUDIO_ROOT", str(root))
    monkeypatch.setenv("STUDIO_LOCK", str(tmp_path / "heavy.lock"))
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(tmp_path / "no-terms.txt"))
    monkeypatch.setenv("STUDIO_RESERVE_GB", "0")
    # Tests take their own lock; they must not wait on a real render running on the machine.
    from studio import heavy

    monkeypatch.setattr(heavy, "other_heavy_processes", lambda: [])
    return root


def fake_words(path: Path) -> None:
    """A Whisper-shaped transcript for the tone bursts (what a speaker 'said')."""
    segs = []
    for a, text in ((1.0, "hello and welcome"), (5.0, "um this is the queue"), (9.0, "thanks for watching")):
        words, t = [], a
        for wd in text.split():
            words.append({"start": round(t, 2), "end": round(t + 0.5, 2), "word": " " + wd})
            t += 0.55
        segs.append({"start": a, "end": t, "text": text, "words": words})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"segments": segs}))


@pytest.fixture(autouse=True)
def no_owner_config(tmp_path, monkeypatch):
    """Tests never read the owner's own studio config: their defaults would change what tests see."""
    monkeypatch.setenv("STUDIO_CONFIG", str(tmp_path / "no-config.toml"))


@pytest.fixture(autouse=True)
def time_limit():
    """No test may run away with the CPU: past the limit the test fails, and the step's tools
    are stopped with it (heavy.run stops its process group on any exception)."""
    limit = int(os.environ.get("STUDIO_TEST_TIMEOUT", "300"))

    def expire(signum, frame):
        raise TimeoutError(f"test ran longer than {limit} s (STUDIO_TEST_TIMEOUT)")

    old = signal.signal(signal.SIGALRM, expire)
    signal.alarm(limit)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def pytest_configure(config):
    """The whole run's floor, set in the process itself (not through monkeypatch): even a test that
    undoes its monkeypatching falls back to these throwaway paths, never the owner's own."""
    import tempfile

    floor = Path(tempfile.mkdtemp(prefix="studio-tests-"))
    (floor / "config.toml").write_text("")
    os.environ["STUDIO_CONFIG"] = str(floor / "config.toml")
    os.environ["STUDIO_ROOT"] = str(floor / "root")
    os.environ["STUDIO_PRIVATE_TERMS"] = str(floor / "no-private-terms.txt")
    os.environ["STUDIO_LOCK"] = str(floor / "heavy.lock")


@pytest.fixture(autouse=True)
def _never_the_owners_own_settings(tmp_path_factory, monkeypatch):
    """Every test starts from an empty studio config and its own studio root, so nothing a test
    does can reach the owner's real config, private terms, comment command or taste database. A
    test that needs settings sets STUDIO_CONFIG (or STUDIO_PRIVATE_TERMS) itself."""
    d = tmp_path_factory.mktemp("isolated")
    (d / "config.toml").write_text("")
    monkeypatch.setenv("STUDIO_CONFIG", str(d / "config.toml"))
    monkeypatch.setenv("STUDIO_ROOT", str(d / "root"))
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(d / "no-private-terms.txt"))  # a test sets its own
    monkeypatch.setenv("STUDIO_LOCK", str(d / "heavy.lock"))
