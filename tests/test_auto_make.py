"""Decisions render by themselves without disturbing what the owner is watching (synthetic only)."""

from __future__ import annotations

import re
import subprocess
import sys
import time

from studio import auto_make
from studio.workdir import write_json

from .conftest import assert_mode
from .test_review_page import _plan, _req, _work, server  # noqa: F401  (the server fixture)


def _wait(cond, secs: float = 10.0) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def test_a_render_starts_after_the_owner_stops_deciding_and_only_when_out_of_date(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_NO_AUTO_MAKE", raising=False)
    w = _work(tmp_path, {"edit": _plan()})
    (w / "review").mkdir(parents=True, exist_ok=True)
    out = tmp_path / "ran.txt"
    stale = {"steps": []}
    argv = [sys.executable, "-c", f"open({str(out)!r}, 'a').write('x')"]
    r = auto_make.Renderer(w, lambda: stale["steps"], delay=0.1, argv=argv)
    r.poke()
    time.sleep(0.5)
    assert not out.exists()  # nothing out of date: nothing runs
    stale["steps"] = ["render"]
    for _ in range(5):  # five decisions in a row: one render
        r.poke()
    assert _wait(lambda: out.exists())
    time.sleep(0.4)
    assert out.read_text() == "x"
    assert_mode(w / "review" / "make.log", 0o600)


def test_decisions_saved_during_a_render_start_one_more(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_NO_AUTO_MAKE", raising=False)
    w = _work(tmp_path, {"edit": _plan()})
    (w / "review").mkdir(parents=True, exist_ok=True)
    out = tmp_path / "ran.txt"
    argv = [sys.executable, "-c", f"import time; time.sleep(0.5); open({str(out)!r}, 'a').write('x')"]
    r = auto_make.Renderer(w, lambda: ["render"], delay=0.05, argv=argv)
    r.poke()
    assert _wait(lambda: r._proc is not None)
    r.poke()  # decided while it renders
    assert _wait(lambda: out.exists() and out.read_text() == "xx", secs=15)


def test_off_switch(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    r = auto_make.Renderer(
        w, lambda: ["render"], delay=0.01, argv=[sys.executable, "-c", "raise SystemExit(9)"]
    )
    r.poke()  # STUDIO_NO_AUTO_MAKE=1 in every test
    assert not auto_make.enabled() and r._timer is None


def test_one_make_per_folder_and_running_sees_anyones(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    assert not auto_make.running(w)
    code = (
        "import sys, time; from studio import auto_make; from studio.workdir import Work\n"
        "with auto_make.make_lock(Work(sys.argv[1])):\n    print('held', flush=True); time.sleep(2)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code, str(w.path)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout and p.stdout.readline().strip() == "held"
        assert auto_make.running(w)
        said = []
        t0 = time.time()
        with auto_make.make_lock(w, say=said.append):  # waits for the other make
            assert time.time() - t0 > 0.5 and said
    finally:
        p.wait(timeout=10)
    assert not auto_make.running(w)


def test_an_open_page_keeps_streaming_the_version_it_loaded(server):  # noqa: F811
    w, port, token = server
    write_json(w / "plan" / "edit.json", {**_plan(), "output": {"file": "v.mp4"}})
    (w / "out").mkdir(exist_ok=True)
    (w / "out" / "v.mp4").write_bytes(b"A" * 5000)
    status, headers, body = _req(port, "GET", f"/?token={token}")
    assert status == 200
    pin = re.search(r'"video_pin":\s*"([^"]+)"', body.decode()).group(1)
    jar = {"Cookie": headers["set-cookie"].split(";")[0]}
    # A render swaps a new file in, the way render.py does (write .part, then rename).
    part = w / "out" / "v.mp4.part"
    part.write_bytes(b"B" * 7000)
    part.replace(w / "out" / "v.mp4")
    status, _, old = _req(port, "GET", f"/media/video?v={pin}", headers={**jar, "Range": "bytes=4000-"})
    assert status == 206 and old == b"A" * 1000  # the rest of the version that's playing
    assert _req(port, "GET", "/media/video", headers=jar)[2] == b"B" * 7000
    assert _req(port, "GET", "/media/video?v=nope", headers=jar)[2] == b"B" * 7000
