"""Review mode, "Tell Claude" requests and frame stills (synthetic work folders only)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from studio import autoreview, cli, owner_requests, review, stills
from studio.review_page import build, page_html, summary
from studio.workdir import read_json

from .conftest import FFMPEG
from .test_review_page import _plan, _req, _work, server  # noqa: F401  (the server fixture)

# ----------------------------------------------------------------------------- requests


def test_requests_save_clean_and_hand_off(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    assert owner_requests.add(w, {"text": "   "}) is None
    assert owner_requests.add(w, "nope") is None
    r = owner_requests.add(
        w,
        {
            "text": " cut the joke ",
            "item": "check:abc",
            "label": "Listen: x",
            "video_t": 12.345,
            "status": "handled",
        },
    )
    assert (
        r["text"] == "cut the joke" and r["status"] == "new" and r["video_t"] == 12.35 and len(r["id"]) == 8
    )
    owner_requests.add(w, {"text": "x" * 9000, "video_t": float("nan")})
    items = owner_requests.load(w)
    assert (
        len(items) == 2 and len(items[1]["text"]) == owner_requests.MAX_TEXT and items[1]["video_t"] is None
    )
    text = summary(w, build(w, with_states=False))
    assert "2 new comments from the review page" in text and "[0:12 · Listen: x] cut the joke" in text
    assert f"--picked-up {r['id']} {items[1]['id']}" in text  # the exact ones it listed
    late = owner_requests.add(w, {"text": "sent while the agent was working"})
    assert owner_requests.mark_handled(w, [r["id"], items[1]["id"]]) == 2
    assert [x["id"] for x in owner_requests.open_requests(w)] == [late["id"]]  # not marked unseen
    assert owner_requests.mark_handled(w) == 1
    assert owner_requests.open_requests(w) == []
    assert "new comment" not in summary(w, build(w, with_states=False))


def test_a_broken_requests_file_is_kept_aside_not_overwritten(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    owner_requests.path(w).parent.mkdir(parents=True)
    owner_requests.path(w).write_text("{not json")
    assert owner_requests.load(w) == []
    assert owner_requests.add(w, {"text": "still works"})["text"] == "still works"
    aside = list(owner_requests.path(w).parent.glob("requests.unreadable-*.json"))
    assert len(aside) == 1 and aside[0].read_text() == "{not json"
    owner_requests.path(w).write_text('{"requests": {"not": "a list"}}')  # valid JSON, wrong shape
    owner_requests.add(w, {"text": "again"})
    assert len(list(owner_requests.path(w).parent.glob("requests.unreadable-*.json"))) == 2


def test_handled_needs_the_ids_or_all(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    owner_requests.add(w, {"text": "one"})
    with pytest.raises(SystemExit, match="ids"):
        cli.main(["review", str(w.path), "--handled"])
    cli.main(["review", str(w.path), "--handled", "all"])
    assert owner_requests.open_requests(w) == []


def test_requests_from_two_processes_are_all_kept(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    code = (
        "import sys; from pathlib import Path; from studio import owner_requests; from studio.workdir import Work\n"
        "w = Work(Path(sys.argv[1]))\n"
        "for i in range(25): owner_requests.add(w, {'text': sys.argv[2] + str(i)})"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(review.__file__).parent.parent)}
    procs = [subprocess.Popen([sys.executable, "-c", code, str(w.path), tag], env=env) for tag in "ab"]
    for i in range(25):
        owner_requests.add(w, {"text": f"c{i}"})
    assert all(p.wait(timeout=60) == 0 for p in procs)
    assert len(owner_requests.load(w)) == 75


def test_the_page_has_tell_claude_and_still_loads_nothing_from_outside(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    owner_requests.add(w, {"text": "</script><b>hi</b>"})
    page = page_html(build(w, with_states=False), nonce="n")
    assert "Tell Claude what to change" in page
    assert "</script><b>" not in page.split('<script id="data"')[1].split("</script>")[0]
    assert page.count('nonce="n"') == 2


# ----------------------------------------------------------------------------- the server


def test_requests_post_needs_the_token_and_the_page_origin(server):  # noqa: F811
    w, port, token = server
    body = json.dumps({"text": "trim the intro", "item": "page", "video_t": 3}).encode()
    n = str(len(body))
    assert _req(port, "POST", "/api/request", body=body, headers={"content-length": n})[0] == 403
    bad = {"content-length": n, "Origin": "http://evil.example"}
    assert _req(port, "POST", f"/api/request?token={token}", body=body, headers=bad)[0] == 403
    empty = json.dumps({"text": ""}).encode()
    assert (
        _req(port, "POST", f"/api/request?token={token}", body=empty, headers={"content-length": "12"})[0]
        == 400
    )
    good = {"content-length": n, "Origin": f"http://127.0.0.1:{port}"}
    status, _, out = _req(port, "POST", f"/api/request?token={token}", body=body, headers=good)
    assert status == 200 and json.loads(out)["request"]["text"] == "trim the intro"
    assert read_json(owner_requests.path(w))["requests"][0]["video_t"] == 3
    state = json.loads(_req(port, "GET", f"/api/state?token={token}")[2])
    assert [r["text"] for r in state["requests"]] == ["trim the intro"]


def test_version_tells_whether_a_page_is_watching_and_changes_with_a_render(server):  # noqa: F811
    w, port, token = server
    probe = lambda: json.loads(_req(port, "GET", f"/api/version?token={token}&probe=1")[2])  # noqa: E731
    first = probe()
    assert first["pid"] == os.getpid() and first["watching"] is False
    assert _req(port, "GET", f"/api/version?token={token}")[0] == 200  # the page polls
    assert probe()["watching"] is True
    out = w / "out" / "video.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"new render")
    assert probe()["rev"] != first["rev"]


def test_the_registry_is_private_and_review_mode_reuses_and_stops_it(server, capsys):  # noqa: F811
    w, port, token = server
    reg = autoreview.registry(w)
    assert stat.S_IMODE(reg.stat().st_mode) == 0o600
    info = autoreview.live(w)
    assert info and info["port"] == port and info["token"] == token
    os.environ["STUDIO_NO_BROWSER"] = "1"
    try:
        cli.main(["review", str(w.path), "--no-open"])  # a second `studio review` reuses it
        assert autoreview.start(w)["port"] == port  # so does review mode
    finally:
        del os.environ["STUDIO_NO_BROWSER"]
    assert "already running" in capsys.readouterr().out
    assert autoreview.stop(w)
    assert not reg.exists() and autoreview.live(w) is None


def test_a_slow_server_is_not_mistaken_for_a_gone_one(tmp_path, monkeypatch):
    w = _work(tmp_path, {"edit": _plan()})
    reg = autoreview.registry(w)
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"pid": os.getpid(), "port": 9, "token": "t"}))
    monkeypatch.setattr(autoreview, "_probe", lambda info: ("unsure", None))
    monkeypatch.setattr(autoreview, "_is_review_server", lambda pid: pid == os.getpid())
    info = autoreview.live(w)
    assert info and info["watching"] is False and reg.exists()  # kept: no second server beside it
    monkeypatch.setattr(autoreview, "_probe", lambda info: ("gone", None))
    assert autoreview.live(w) is None and not reg.exists()


def test_a_pid_that_is_not_a_review_server_is_never_signalled(tmp_path, monkeypatch):
    w = _work(tmp_path, {"edit": _plan()})
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert not autoreview._is_review_server(stranger.pid)
        reg = autoreview.registry(w)
        reg.parent.mkdir(parents=True)
        reg.write_text(json.dumps({"pid": stranger.pid, "port": 9, "token": "t"}))
        monkeypatch.setattr(autoreview, "_probe", lambda info: ("unsure", None))
        assert autoreview.live(w) is None and not reg.exists()  # a stranger, not a busy server
        killed = []
        monkeypatch.setattr(autoreview.os, "kill", lambda pid, sig: killed.append((pid, sig)))
        monkeypatch.setattr(autoreview, "live", lambda w: {"pid": stranger.pid, "port": 9, "token": "t"})
        reg.write_text(json.dumps({"pid": stranger.pid, "port": 9, "token": "t"}))
        monkeypatch.setattr(autoreview.time, "sleep", lambda s: None)
        assert autoreview.stop(w)
        assert not any(sig == autoreview.signal.SIGTERM for _, sig in killed)
    finally:
        monkeypatch.undo()  # os.kill and time.sleep back, to end the stranger
        stranger.kill()
        stranger.wait()


def test_a_stale_registry_is_dropped(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    reg = autoreview.registry(w)
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"pid": 1, "port": 9, "token": "t"}))
    assert autoreview.live(w) is None and not reg.exists()
    assert not autoreview.stop(w)


def test_an_idle_server_stops_by_itself(tmp_path, monkeypatch):
    w = _work(tmp_path, {"edit": _plan()})
    monkeypatch.setattr(review, "print", lambda *a, **k: None, raising=False)
    t = threading.Thread(
        target=review.serve, args=(w,), kwargs={"open_browser": False, "idle_s": 0.4}, daemon=True
    )
    t.start()
    t.join(timeout=10)
    assert not t.is_alive()
    assert not autoreview.registry(w).exists()


# ----------------------------------------------------------------------------- the setting


@pytest.mark.parametrize(
    ("text", "want"),
    [(None, False), ("auto_review = true\n", True), ("auto_review = false\n", False),
     ('auto_review = "yes"\n', False), ("auto_review = [\n", False),
     ('default_presenter = "camera"\nauto_review = true\n', True)],
)  # fmt: skip
def test_auto_review_reads_the_owners_config_and_never_breaks_a_make(tmp_path, monkeypatch, text, want):
    cfg = tmp_path / "config.toml"
    if text is not None:
        cfg.write_text(text)
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    monkeypatch.delenv("STUDIO_AUTO_REVIEW", raising=False)
    assert autoreview.enabled() is want
    monkeypatch.setenv("STUDIO_AUTO_REVIEW", "0")
    assert autoreview.enabled() is False


def test_idle_hours_setting(monkeypatch):
    monkeypatch.setenv("STUDIO_REVIEW_IDLE_HOURS", "nan")
    assert autoreview.idle_seconds() == autoreview.IDLE_HOURS * 3600
    monkeypatch.setenv("STUDIO_REVIEW_IDLE_HOURS", "0.5")
    assert autoreview.idle_seconds() == 1800


# ----------------------------------------------------------------------------- stills


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
def test_stills_are_cut_once_cached_and_renewed_with_a_new_render(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    video = w / "out" / "video.mp4"
    video.parent.mkdir(parents=True)
    subprocess.run(
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10:duration=4", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )  # fmt: skip
    m = {
        "video": {"path": str(video), "exists": True, "duration": 4.0, "chapters": [{"t": 0, "title": "a"}, {"t": 2, "title": "b"}]},
        "checks": [{"id": "c1", "spans": [[2.4, 3.0]], "source_in": 10.0}, {"id": "c2", "spans": [], "source_in": 1.0}],
        "clips": [],
        "privacy": None,
    }  # fmt: skip
    got = stills.attach(w, m, make=True)
    assert set(got) == {"ch0", "ch1", "ck:c1"}  # c2 isn't in the cut and the fake recording isn't a video
    files = {p.name for p in stills.folder(w).glob("*.jpg")}
    assert len(files) == 3 and all(stills.NAME.fullmatch(f) for f in files)
    assert stills.attach(w, dict(m)) == got  # cached: nothing to cut
    time.sleep(0.01)
    os.utime(video, None)  # a new render
    again = stills.attach(w, m, make=True)
    assert set(again) == set(got) and set(again.values()).isdisjoint(got.values())
    assert {p.name for p in stills.folder(w).glob("*.jpg")}.isdisjoint(files)  # old ones pruned


def test_stills_are_served_only_from_their_folder(server):  # noqa: F811
    w, port, token = server
    d = stills.folder(w)
    d.mkdir(parents=True)
    (d / "0123456789abcdef.jpg").write_bytes(b"jpg")
    assert _req(port, "GET", f"/f/review/stills/0123456789abcdef.jpg?token={token}")[0] == 200
    assert _req(port, "GET", f"/f/review/decisions.json?token={token}")[0] == 404
    (w / "review" / "0123456789abcdef.jpg").write_bytes(b"outside the stills folder")
    for name in ("..%2F0123456789abcdef.jpg", "%2E%2E%2F0123456789abcdef.jpg", "..%2Fserver.json"):
        assert _req(port, "GET", f"/f/review/stills/{name}?token={token}")[0] == 404
