"""Lip-sync mascot: the pure timing rules, the mode switch, and a whole run on synthetic data with
a stand-in for Rhubarb and solid-colour mouth drawings (no real art, audio or models)."""

from __future__ import annotations

import json
import subprocess
import sys
from array import array

import pytest

from studio import config, heavy, lipsync, steps
from studio.steps import mascot as mascot_step
from studio.steps.prep import describe_files, init_work
from studio.workdir import Work, read_json, write_json

from .conftest import FFMPEG, fake_words

# ----------------------------------------------------------------------------- pure rules


def test_split_spans_cuts_at_the_longest_pause():
    gaps = [(10.0, 12.0), (16.0, 16.2), (17.0, 18.0), (19.5, 19.6)]  # 10-12: too early to use
    pieces = lipsync.split_spans([(0.0, 25.0)], gaps, 20.0)
    assert pieces == [(0.0, 17.5), (17.5, 25.0)]
    assert lipsync.split_spans([(0.0, 25.0)], [], 20.0) == [(0.0, 20.0), (20.0, 25.0)]
    assert lipsync.split_spans([(3.0, 4.0)], [], 20.0) == [(3.0, 4.0)]


def test_word_gaps():
    assert lipsync.word_gaps([(2.0, 2.5), (0.0, 1.0), (1.0, 1.5)]) == [(1.5, 2.0)]


def test_parse_cues_reads_unknown_shapes_as_rest():
    doc = {"mouthCues": [{"start": 0.0, "end": 0.1, "value": "B"}, {"start": 0.1, "end": 0.2, "value": "?"}]}
    assert lipsync.parse_cues(doc) == [(0.0, 0.1, "B"), (0.1, 0.2, "X")]


def test_frame_mouths_maps_shapes_and_rests_outside_pieces():
    cues = [(0.0, 0.1, "A"), (0.1, 0.3, "D"), (0.3, 0.5, "G"), (0.5, 1.0, "H")]
    frames = lipsync.frame_mouths([(1.0, 2.0, cues)], 3.0, 10)
    assert len(frames) == 30
    assert frames[:10] == ["X"] * 10  # before the piece
    assert frames[10:20] == ["X", "D", "D", "B", "B", "C", "C", "C", "C", "C"]
    assert frames[20:] == ["X"] * 10  # after it


def test_envelope_and_bob_are_bounded_and_smooth():
    rate, fps = 1000, 10
    quiet = [10, -10] * 500  # 1 s of room noise
    loud = [8000, -8000] * 500  # 1 s of voice
    env = lipsync.envelope(array("h", quiet + loud + quiet), rate, fps, 30)
    assert all(0.0 <= e <= 1.0 for e in env)
    assert max(env[:10]) < 0.1 and env[19] > 0.9
    lifts = lipsync.bob_offsets(env, 6)
    assert max(lifts) == 6 and lifts[0] == 0
    assert all(abs(a - b) <= 1 for a, b in zip(lifts, lifts[1:], strict=False))


# ----------------------------------------------------------------------------- the mode switch


def _work(tmp_path, source: dict, mascot: dict | None) -> Work:
    w = Work(tmp_path / "w")
    (w / "plan").mkdir(parents=True)
    write_json(w / "source.json", source)
    write_json(w / "plan" / "edit.json", {"program": [], **({"mascot": mascot} if mascot else {})})
    return w


def test_lipsync_is_the_default_and_needs_no_camera(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_MASCOT", raising=False)
    monkeypatch.delenv("STUDIO_MASCOT_MODE", raising=False)
    w = _work(tmp_path, {"camera": None}, {"name": "m"})
    assert mascot_step.mascot_mode(w) == "lipsync"
    assert mascot_step.mascot_enabled(w)
    w = _work(tmp_path / "b", {"camera": None}, {"name": "m", "mode": "liveportrait"})
    assert not mascot_step.mascot_enabled(w)  # liveportrait needs the camera
    w = _work(tmp_path / "c", {"camera": None}, {"name": "m", "mode": "puppets"})
    with pytest.raises(SystemExit, match="mascot mode"):
        mascot_step.mascot_mode(w)
    w = _work(tmp_path / "d", {"camera": None}, None)
    assert not mascot_step.mascot_enabled(w)


def test_cli_writes_the_mode_into_the_plan(tmp_path):
    from studio.cli import _ensure_plan

    w = _work(tmp_path, {"camera": None, "duration": 5.0}, {"name": "m", "fps": 24})
    _ensure_plan(w, None, None, "liveportrait")
    assert read_json(w / "plan" / "edit.json")["mascot"] == {"name": "m", "fps": 24, "mode": "liveportrait"}


def test_missing_rhubarb_says_how_to_get_it(tmp_path, monkeypatch, studio_root):
    import dataclasses

    from studio.steps import lipsync as lipsync_step

    real = config.tools()
    monkeypatch.setattr(config, "tools", lambda: dataclasses.replace(real, rhubarb=None))
    w = _work(tmp_path, {"camera": None}, {"name": "m"})
    with pytest.raises(SystemExit, match="Rhubarb"):
        lipsync_step.cues_for(w, {}, {"items": []}, None)


def test_heavy_run_feeds_stdin(tmp_path):
    out = tmp_path / "out.bin"
    heavy.run(
        [sys.executable, "-c", f"import sys; open({str(out)!r}, 'wb').write(sys.stdin.buffer.read())"],
        tmp_path / "log.txt",
        feed=lambda pipe: [pipe.write(b"abc") for _ in range(1000)],
    )
    assert out.read_bytes() == b"abc" * 1000


# ----------------------------------------------------------------------------- a whole run

FAKE_RHUBARB = """#!{python}
# Stand-in for Rhubarb Lip Sync: alternates D and B every 0.2 s over the audio, then rests.
import json, sys, wave
args = sys.argv[1:]
out = args[args.index("-o") + 1]
with wave.open(args[-1]) as w:
    dur = w.getnframes() / w.getframerate()
cues, t, shapes = [], 0.0, "DB"
while t < dur - 0.2:
    cues.append({{"start": round(t, 2), "end": round(t + 0.2, 2), "value": shapes[len(cues) % 2]}})
    t += 0.2
cues.append({{"start": round(t, 2), "end": round(dur, 2), "value": "X"}})
json.dump({{"metadata": {{"duration": dur}}, "mouthCues": cues}}, open(out, "w"))
"""

COLOURS = {"X": "black", "B": "red", "C": "green", "D": "blue", "E": "yellow", "F": "white"}


def _colour_at(frame: bytes) -> str:
    """The solid colour of a tiny rgb24 frame (its middle pixel)."""
    r, g, b = frame[len(frame) // 2 // 3 * 3 : len(frame) // 2 // 3 * 3 + 3]
    best = {
        "black": (0, 0, 0),
        "red": (255, 0, 0),
        "green": (0, 128, 0),
        "blue": (0, 0, 255),
        "yellow": (255, 255, 0),
        "white": (255, 255, 255),
    }
    return min(best, key=lambda k: sum((x - y) ** 2 for x, y in zip(best[k], (r, g, b), strict=True)))


def test_lipsync_track_end_to_end(recording, studio_root, tmp_path, monkeypatch):
    if not FFMPEG:
        pytest.skip("ffmpeg not available")
    # A mascot that brings its own (synthetic) drawings, so no LivePortrait is needed.
    mascots = tmp_path / "mascots"
    d = mascots / "dot"
    d.mkdir(parents=True)
    for k, c in COLOURS.items():
        subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={c}:s=96x96",
                "-frames:v",
                "1",
                str(d / f"{k}.png"),
            ],
            check=True,
        )
    write_json(
        d / "mascot.json", {"image": "B.png", "still": "X.png", "mouths": {k: f"{k}.png" for k in COLOURS}}
    )
    monkeypatch.setenv("STUDIO_MASCOTS", str(mascots))
    fake = tmp_path / "rhubarb"
    fake.write_text(FAKE_RHUBARB.format(python=sys.executable))
    fake.chmod(0o755)
    monkeypatch.setenv("STUDIO_RHUBARB", str(fake))

    w = Work(studio_root / "lip")
    # No camera: lip-sync doesn't need one.
    init_work(w, describe_files(recording["screen"], None, recording["mic"], name="lip"))
    plan = {
        "version": 1,
        "program": [
            {"type": "card", "name": "title", "duration": 1.0, "text": "Title"},
            {"type": "source", "name": "body", "ranges": [[0, w.source["duration"]]]},
        ],
        "tighten": {"silence": False, "fillers": False},
        "privacy": {"skip": True},
        "mascot": {"name": "dot", "size": 64, "bob_px": 4, "cue_seconds": 4, "cue_jobs": 2},
    }
    write_json(w / "plan" / "edit.json", plan)
    fake_words(w / "transcript" / "words.json")
    steps.run_step(w, "prep-audio")
    w.mark_done("transcribe", steps.state(w, "transcribe")[1], [w / "transcript" / "words.json"], {})
    for name in ["silence", "timeline", "audio", "mascot"]:
        steps.run_step(w, name)

    info = read_json(w / "mascot" / "track.json")
    tl = read_json(w / "cut" / "timeline.json")
    assert info["mode"] == "lipsync" and info["frames"] == round(tl["duration"] * 30)
    assert info["pieces"] >= 3  # ~11 s of body in pieces of at most 4 s
    raw = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(w / "mascot" / "track.mp4"), "-vf", "scale=8:8", "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    frames = [raw[i : i + 192] for i in range(0, len(raw), 192)]
    assert len(frames) == info["frames"]
    seen = [_colour_at(f) for f in frames]
    assert set(seen[:30]) == {"black"}  # the title card: the mascot rests
    body = seen[30:]
    assert {"red", "blue"} <= set(body)  # D and B from the cues
    # Cues are kept by content: a second run reads none again.
    cue_files = sorted(p.name for p in (w / "mascot" / "cues").glob("*.json"))
    (w / "mascot" / "track.mp4").unlink()  # the step must run again, but its cues are kept
    steps.run_step(w, "mascot")
    assert sorted(p.name for p in (w / "mascot" / "cues").glob("*.json")) == cue_files
    assert not list((w / "mascot" / "cues").glob("*.wav"))

    # The render lays the track over the bottom-right corner although there is no camera.
    steps.run_step(w, "render")
    assert (w / "out" / "video.mp4").exists()
    assert json.loads((w / "render" / "render.json").read_text())["mascot"] is True


def test_run_many_stops_the_others_when_one_fails(tmp_path):
    import os
    import time

    pid_file = tmp_path / "sleeper.pid"
    sleeper = [
        sys.executable,
        "-c",
        f"import os,time; open({str(pid_file)!r},'w').write(str(os.getpid())); time.sleep(60)",
    ]
    failer = [
        sys.executable,
        "-c",
        f"import os,time\nwhile not os.path.exists({str(pid_file)!r}): time.sleep(0.05)\nraise SystemExit(3)",
    ]
    t0 = time.monotonic()
    with pytest.raises(SystemExit, match="exit 3"):
        heavy.run_many([(sleeper, tmp_path / "a.log"), (failer, tmp_path / "b.log")], 2)
    assert time.monotonic() - t0 < 20
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_a_new_mouth_set_needs_liveportrait_or_drawings(tmp_path, monkeypatch):
    import dataclasses

    from studio.steps import lipsync as lipsync_step

    d = tmp_path / "m"
    d.mkdir()
    (d / "open.png").write_bytes(b"not really a png")
    real = config.tools()
    monkeypatch.setattr(
        config, "tools", lambda: dataclasses.replace(real, liveportrait_dir=None, liveportrait_python=None)
    )
    with pytest.raises(SystemExit, match="no mouth set"):
        lipsync_step.ensure_mouths(d, {"image": "open.png"}, tmp_path / "log.txt")
    # A set made earlier for these same images is reused without LivePortrait.
    spec = {"image": "open.png"}
    (d / "mouths").mkdir()
    for k in lipsync.MOUTHS:
        (d / "mouths" / f"{k}.png").write_bytes(b"x")
    write_json(d / "mouths" / "mouths.json", lipsync_step.mouth_spec(d, spec))
    assert set(lipsync_step.ensure_mouths(d, spec, tmp_path / "log.txt")) == set(lipsync.MOUTHS)
    with pytest.raises(SystemExit, match="missing"):
        lipsync_step.ensure_mouths(d, {"image": "open.png", "mouths": {"X": "a.png"}}, tmp_path / "log.txt")


def test_run_many_keeps_each_success_as_it_finishes(tmp_path):
    ok = [sys.executable, "-c", "pass"]
    bad = [sys.executable, "-c", "import time; time.sleep(0.5); raise SystemExit(2)"]
    kept = []
    with pytest.raises(SystemExit):
        heavy.run_many([(ok, tmp_path / "a.log"), (bad, tmp_path / "b.log")], 2, on_done=kept.append)
    assert kept == [0]


def test_odd_mascot_size_is_refused(tmp_path, monkeypatch):
    mascots = tmp_path / "mascots"
    (mascots / "m").mkdir(parents=True)
    write_json(mascots / "m" / "mascot.json", {"image": "open.png"})
    monkeypatch.setenv("STUDIO_MASCOTS", str(mascots))
    w = _work(tmp_path, {"camera": None}, {"name": "m", "size": 301})
    with pytest.raises(SystemExit, match="even"):
        mascot_step._settings(w)


def test_the_same_piece_twice_is_read_once(tmp_path, monkeypatch):
    """A hook reused later in the video: identical audio and words make one cue file, one read."""
    import math
    import wave

    from studio.steps import lipsync as lipsync_step

    w = Work(tmp_path / "w")
    (w / "audio").mkdir(parents=True)
    tone = array("h", (int(8000 * math.sin(i / 8)) for i in range(16000 * 2)))
    with wave.open(str(w / "audio" / "program.wav"), "wb") as o:
        o.setnchannels(1)
        o.setsampwidth(2)
        o.setframerate(16000)
        o.writeframes(tone.tobytes() + bytes(16000 * 2) + tone.tobytes())  # tone, 1 s silence, tone
    fake_words(w / "transcript" / "words.json")
    tl = {
        "items": [
            {
                "type": "source",
                "name": "a",
                "segments": [{"prog_start": 0.0, "src_start": 50.0, "src_end": 52.0}],
            },
            {"type": "card", "name": "c"},
            {
                "type": "source",
                "name": "b",
                "segments": [{"prog_start": 3.0, "src_start": 50.0, "src_end": 52.0}],
            },
        ]
    }
    fake = tmp_path / "rhubarb"
    calls = tmp_path / "calls.txt"
    fake.write_text(FAKE_RHUBARB.format(python=sys.executable) + f"open({str(calls)!r}, 'a').write('x')\n")
    fake.chmod(0o755)
    monkeypatch.setenv("STUDIO_RHUBARB", str(fake))
    st = {"cue_seconds": 60, "cue_jobs": 2, "recognizer": "phonetic"}
    out = lipsync_step.cues_for(w, st, tl, None)
    assert [(a, b) for a, b, _ in out] == [(0.0, 2.0), (3.0, 5.0)]
    assert out[0][2] == out[1][2] and out[0][2]
    assert calls.read_text() == "x"


def test_remote_runner_offloads_only_liveportrait(tmp_path, monkeypatch):
    """--runner remote sends LivePortrait away; lip-sync still runs here, under the heavy slot."""
    monkeypatch.delenv("STUDIO_MASCOT_MODE", raising=False)
    step = steps.get("mascot")
    assert not step.runs_remote(_work(tmp_path, {"camera": None}, {"name": "m"}))
    assert step.runs_remote(_work(tmp_path / "b", {"camera": "c.mp4"}, {"name": "m", "mode": "liveportrait"}))
