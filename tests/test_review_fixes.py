"""Regression tests for review findings on the first version (all synthetic)."""

from __future__ import annotations

import array
import http.client
import threading
import time
import wave
from pathlib import Path

import pytest

from studio import steps
from studio.steps import Step
from studio.steps.audio import _copy_faded
from studio.steps.clips import _first_part
from studio.steps.mascot import plan_chunks
from studio.subtitles import Cue, corrected
from studio.timeline import Tighten, build_timeline
from studio.workdir import Work, write_json


def _hook_then_body():
    program = [
        {"type": "source", "name": "hook", "ranges": [[100, 104]]},
        {"type": "source", "name": "body", "ranges": [[10, 30]]},
    ]
    return build_timeline(program, 200.0, [], None, Tighten(silence=False))


def test_a_chunk_never_runs_backwards_in_the_recording():
    chunks = plan_chunks(_hook_then_body(), 20, None)
    for c in chunks:
        assert len({c["part"]}) == 1
        for (_, b), (a2, _) in zip(c["ranges"], c["ranges"][1:], strict=False):
            assert a2 >= b - 1e-6
    assert chunks[0]["ranges"] == [[100, 104]]
    assert abs(sum(c["dur"] for c in chunks) - 24) < 1e-6


def test_a_clip_without_a_part_stays_in_the_first_part_that_uses_it():
    program = [
        {"type": "source", "name": "hook", "ranges": [[50, 55]]},
        {"type": "source", "name": "body", "ranges": [[0, 100]]},
    ]
    tl = build_timeline(program, 200.0, [], None, Tighten(silence=False))
    assert _first_part(tl, 51, 54) == "hook"
    assert _first_part(tl, 70, 80) == "body"


def test_an_input_changed_during_a_run_leaves_the_step_stale(tmp_path, studio_root):
    w = Work(tmp_path / "w")
    write_json(w / "source.json", {"screen": ""})
    src = w / "in.txt"
    src.write_text("v1")

    def run(work: Work) -> None:
        src.write_text("v2")  # e.g. the owner saves a review decision while the render runs
        (work / "out.txt").write_text("done")

    steps.REGISTRY["_probe"] = Step(
        name="_probe", summary="probe", run=run, inputs=lambda w: [src], outputs=lambda w: [w / "out.txt"]
    )
    try:
        steps.run_step(w, "_probe")
        assert steps.state(w, "_probe")[0] == "stale"
    finally:
        del steps.REGISTRY["_probe"]


def test_privacy_caches_reset_when_settings_or_recording_change(tmp_path):
    from studio.steps.privacy import _reset_if_stale

    w = Work(tmp_path / "w")
    (w / "privacy" / "frames").mkdir(parents=True)
    _reset_if_stale(w, "key-a")
    (w / "privacy" / "hits.jsonl").write_text('{"file": "000001.jpg", "t": 0, "hits": []}\n')
    (w / "privacy" / "frames.json").write_text("[]")
    _reset_if_stale(w, "key-a")
    assert (w / "privacy" / "hits.jsonl").exists()
    _reset_if_stale(w, "key-b")  # a new private term, rules version or recording
    assert not (w / "privacy" / "hits.jsonl").exists()
    assert not (w / "privacy" / "frames.json").exists()


def test_audio_fades_only_the_ends_and_streams_in_blocks(tmp_path):
    src, out = tmp_path / "in.wav", tmp_path / "out.wav"
    with wave.open(str(src), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(1000)
        f.writeframes(array.array("h", [1000] * 500).tobytes())
    with wave.open(str(src), "rb") as s, wave.open(str(out), "wb") as o:
        o.setnchannels(1)
        o.setsampwidth(2)
        o.setframerate(1000)
        _copy_faded(s, o, 100, 300, 500, fade=10, block=7)  # blocks smaller than the fade
    with wave.open(str(out), "rb") as f:
        data = array.array("h", f.readframes(f.getnframes()))
    assert len(data) == 300
    assert data[0] == 0 and data[5] == 500 and data[150] == 1000 and data[-1] == 0
    assert list(data[10:290]) == [1000] * 280


def test_caption_name_fixes():
    cs = [Cue(0, 1, "i use cloud code and t3 code"), Cue(1, 2, "cloud-native stays")]
    corrected(cs, {"cloud code": "Claude Code", "t3 code": "T3 Code", "cloud": "Claude"})
    assert cs[0].text == "i use Claude Code and T3 Code"
    assert cs[1].text == "cloud-native stays"


@pytest.fixture
def review_server(tmp_path):
    from studio import review

    w = Work(tmp_path / "w")
    screen = tmp_path / "screen.mp4"
    screen.write_bytes(b"x" * 1000)
    write_json(w / "source.json", {"screen": str(screen)})
    (w / "privacy").mkdir(parents=True)
    (w / "privacy" / "report.html").write_text("<html>report</html>")
    started = {}
    orig = review.ThreadingHTTPServer

    class Capture(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            started["srv"] = self

    review.ThreadingHTTPServer = Capture
    printed = []
    review.print = lambda *a, **k: printed.append(a[0])  # type: ignore[attr-defined]
    t = threading.Thread(target=review.serve, args=(w,), kwargs={"open_browser": False}, daemon=True)
    t.start()
    for _ in range(100):
        if printed:
            break
        time.sleep(0.05)
    review.ThreadingHTTPServer = orig
    del review.print
    port = started["srv"].server_address[1]
    token = printed[0].split("token=")[1].split()[0]
    yield port, token
    started["srv"].shutdown()


def _get(port, path, host=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    c.request("GET", path, headers=h)
    r = c.getresponse()
    return r.status, r.getheader("set-cookie"), r.read()


def test_review_server_needs_the_token_everywhere_and_its_own_host(review_server):
    port, token = review_server
    assert _get(port, "/media/screen")[0] == 403
    assert _get(port, "/")[0] == 403
    assert _get(port, f"/?token={token}", host=f"evil.example:{port}")[0] == 403
    status, cookie, body = _get(port, f"/?token={token}")
    assert status == 200 and b"report" in body and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    jar = cookie.split(";")[0]
    status, _, body = _get(port, "/media/screen", headers={"Cookie": jar, "Range": "bytes=-10"})
    assert status == 206 and len(body) == 10
    assert _get(port, "/media/screen", headers={"Cookie": jar, "Range": "bytes=5000-"})[0] == 416
    assert _get(port, "/media/screen", headers={"Cookie": "studio_review=wrong"})[0] == 403


def test_tool_paths_under_the_studio_folder_still_count_as_heavy(monkeypatch):
    """A leftover render ffmpeg (its paths are under ~/Movies/studio) must block the next step."""
    from studio import heavy

    def fake_run(cmd, capture_output=True, text=True):
        class R:
            stdout = ""

        r = R()
        if cmd[:2] == ["pgrep", "-fl"] and cmd[2] == "ffmpeg":
            r.stdout = "99999 ffmpeg -i /Users/x/Movies/studio/rec/screen.mp4 out.mp4\n"
        return r

    monkeypatch.setattr(heavy.subprocess, "run", fake_run)
    assert heavy.other_heavy_processes() and "ffmpeg" in heavy.other_heavy_processes()[0]
    assert Path(heavy.__file__).exists()
