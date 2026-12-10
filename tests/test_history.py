"""Project history and the live view (synthetic only: made-up bytes stand in for videos)."""

from __future__ import annotations

import json
import os

import pytest

from studio import history, projects
from studio.workdir import Work, write_json

from .test_review_page import _plan, _req, _work, server  # noqa: F401  (the server fixture)


def _render(w: Work, data: bytes) -> None:
    """What the render step does: write a new file and rename it over the old one."""
    out = w / "out" / "video.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_suffix(".part.mp4")
    part.write_bytes(data)
    part.replace(out)


def _clips(w: Work, files: dict[str, bytes]) -> None:
    (w / "clips").mkdir(parents=True, exist_ok=True)
    index = []
    for name, data in files.items():
        (w / "clips" / f"{name}-16x9.mp4").write_bytes(data)
        (w / "clips" / f"{name}-9x16.mp4").write_bytes(data + b"v")
        index.append({"name": name, "seconds": 12.0, "files": [f"{name}-16x9.mp4", f"{name}-9x16.mp4"]})
    write_json(w / "clips" / "clips.json", {"clips": index})


@pytest.fixture(autouse=True)
def _no_posters(monkeypatch):
    monkeypatch.setattr(history, "_poster", lambda video, dst: None)
    monkeypatch.setattr(history, "_duration", lambda video: 42.0)


def test_one_project_holds_the_long_cut_and_every_clip_with_its_versions(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    _render(w, b"first render")
    _clips(w, {"a": b"clip a", "b": b"clip b", "c": b"clip c"})
    history.snapshot(w, "render")
    history.snapshot(w, "clips")
    vids = history.videos(w)
    assert [v["id"] for v in vids] == ["main", "clip-a", "clip-b", "clip-c"]  # 4 videos, one folder
    assert all(v["exists"] for v in vids)

    _render(w, b"second render")
    history.snapshot(w, "render")
    history.snapshot(w, "render")  # nothing changed: no new version
    _clips(w, {"a": b"clip a", "b": b"clip b v2", "c": b"clip c"})
    history.snapshot(w, "clips")  # only b changed
    doc = history.load(w)["videos"]
    assert [e["v"] for e in doc["main"]] == [1, 2]
    assert [e["v"] for e in doc["clip-b"]] == [1, 2]
    assert [e["v"] for e in doc["clip-a"]] == [1]
    # the old long cut is still there as it was, though the render replaced out/video.mp4
    assert history.version_file(w, "main", 1).read_bytes() == b"first render"
    assert history.version_file(w, "main", 2).read_bytes() == b"second render"
    assert history.version_file(w, "clip-b", 1, vertical=True).read_bytes() == b"clip bv"
    # a clip version is a copy: rewriting the clip in place can't change history
    (w / "clips" / "b-16x9.mp4").write_bytes(b"overwritten in place")
    assert history.version_file(w, "clip-b", 2).read_bytes() == b"clip b v2"


def test_only_the_newest_versions_keep_their_files(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_HISTORY_KEEP", "2")
    w = _work(tmp_path, {"edit": _plan()})
    for i in range(4):
        _render(w, f"render {i}".encode())
        history.snapshot(w, "render")
    vers = history.load(w)["videos"]["main"]
    assert [e["v"] for e in vers] == [1, 2, 3, 4]  # every version stays listed
    assert [bool(e.get("pruned")) for e in vers] == [True, True, False, False]
    assert history.version_file(w, "main", 1) is None
    assert history.version_file(w, "main", 4).read_bytes() == b"render 3"
    assert not (w / "history" / "main" / "v1.mp4").exists()


def test_version_files_never_leave_the_history_folder(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    _render(w, b"x")
    history.snapshot(w, "render")
    doc = history.load(w)
    doc["videos"]["main"][0]["files"] = ["../source.json"]
    write_json(w / "history" / "versions.json", doc)
    assert history.version_file(w, "main", 1) is None
    assert history.version_file(w, "../main", 1) is None
    assert history.version_file(w, "clip-../../x", 1) is None


def test_the_live_view_says_what_is_being_made_and_what_waits(tmp_path):
    w = _work(tmp_path, {"edit": _plan(clips=[{"name": "teaser", "source_in": 1, "source_out": 9}])})
    order = ["timeline", "render", "clips", "kit"]
    with history.recording(w, order, "a comment") as live:
        live.step_start("timeline")
        live.step_end("timeline", ran=False)
        live.step_start("render")
        st = history.live_state(w)
        assert st["make"]["status"] == "running" and st["make"]["current"] == "render"
        assert st["videos"]["main"] == {"state": "making", "step": "render"}
        assert st["videos"]["clip-teaser"]["state"] == "queued"  # planned, cut after the render
        _render(w, b"new")
        history.snapshot(w, "render")
        live.step_end("render", ran=True, seconds=3.0)
    st = history.live_state(w)
    assert st["make"]["status"] == "done"
    assert st["videos"]["main"] == {"state": "idle"}
    v1 = history.load(w)["videos"]["main"][0]
    assert v1["reason"] == "a comment" and "render" in v1["reran"]
    kinds = [e["event"] for e in history.events(w)]
    assert kinds[0] == "make-start" and "step-done" in kinds and kinds[-1] == "make-done"


def test_a_make_that_died_reads_as_stopped(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    write_json(
        w / "history" / "live.json",
        {"make": {"status": "running", "pid": 2**22 + 12345, "order": ["render"], "current": "render"}},
    )
    st = history.live_state(w)
    assert st["make"]["status"] == "stopped"
    assert st["videos"]["main"]["state"] == "idle"


def test_a_failed_make_is_recorded(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    with pytest.raises(SystemExit), history.recording(w, ["render"], None) as live:
        live.step_start("render")
        raise SystemExit("render: ffmpeg failed")
    m = history.read_live(w)["make"]
    assert m["status"] == "failed" and "ffmpeg failed" in m["error"]


def test_every_project_in_the_studio_folder_is_listed(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    for src, name in (("one", "alpha"), ("two", "beta")):
        (tmp_path / src).mkdir()
        _work(tmp_path / src, {"edit": _plan()}).path.rename(root / name)
    alpha, beta = Work(root / "alpha"), Work(root / "beta")
    (root / "not-a-project").mkdir()
    _render(beta, b"b")
    history.snapshot(beta, "render")
    with history.recording(alpha, ["render"], None) as live:
        live.step_start("render")
        items = projects.listing(beta)
        assert [p["name"] for p in items] == ["alpha", "beta"]  # the one making now comes first
        assert items[0]["make"]["status"] == "running"
        assert items[1]["here"] and items[1]["open"] and "link" not in items[0]
    assert projects._project_dir(beta, "../root") is None
    assert projects._project_dir(beta, "not-a-project") is None
    assert projects._project_dir(beta, "alpha") == alpha.path


def test_the_server_serves_the_project_its_versions_and_all_projects(server):  # noqa: F811
    w, port, token = server
    _render(w, b"version one")
    history.snapshot(w, "render")
    _render(w, b"version two")
    history.snapshot(w, "render")
    for path in ("/api/project", "/media/history?video=main&v=1", "/projects", "/api/projects"):
        assert _req(port, "GET", path)[0] == 403, path  # the token guards all of it
    status, _h, body = _req(port, "GET", f"/api/project?token={token}")
    p = json.loads(body)
    assert status == 200 and p["videos"][0]["id"] == "main"
    assert [e["v"] for e in p["videos"][0]["versions"]] == [1, 2]
    assert "fp" not in p["videos"][0]["versions"][0]
    status, _h, body = _req(port, "GET", f"/media/history?video=main&v=1&token={token}")
    assert status == 200 and body == b"version one"
    assert _req(port, "GET", f"/media/history?video=main&v=9&token={token}")[0] == 404
    assert _req(port, "GET", f"/media/history?video=../x&v=1&token={token}")[0] == 404
    status, headers, body = _req(port, "GET", f"/projects?token={token}")
    assert (
        status == 200 and b"Projects" in body and "default-src 'none'" in headers["content-security-policy"]
    )
    status, _h, body = _req(port, "GET", f"/api/projects?token={token}")
    assert status == 200 and json.loads(body)["projects"][0]["name"] == w.name
    status, _h, body = _req(port, "GET", f"/?token={token}")
    assert status == 200 and b'id="project"' in body
    bad = json.dumps({"name": "../../etc"}).encode()
    hdr = {"content-length": str(len(bad)), "content-type": "application/json"}
    assert _req(port, "POST", f"/api/projects/open?token={token}", headers=hdr, body=bad)[0] == 404


def test_the_long_cut_version_is_a_hard_link_where_possible(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    _render(w, b"linked")
    history.snapshot(w, "render")
    assert os.stat(w / "out" / "video.mp4").st_ino == os.stat(history.version_file(w, "main", 1)).st_ino


def test_a_project_made_before_history_adopts_what_it_holds_as_v1(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    _render(w, b"old render")
    write_json(w.done_file("render"), {"outputs": ["out/video.mp4"]})
    _clips(w, {"a": b"clip a"})
    history.adopt(w)
    doc = history.load(w)["videos"]
    assert [e["v"] for e in doc["main"]] == [1] and [e["v"] for e in doc["clip-a"]] == [1]
    assert doc["main"][0]["reason"] == "made before history was kept"
    _render(w, b"newer")
    history.adopt(w)  # once only
    assert len(history.load(w)["videos"]["main"]) == 1


def test_a_clip_with_a_long_name_still_gets_history(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    name = "a-" + "very-long-clip-title-" * 6
    _clips(w, {name: b"long"})
    history.snapshot(w, "clips")
    assert history.version_file(w, f"clip-{name}", 1).read_bytes() == b"long"


def test_a_pid_now_used_by_another_program_is_not_a_running_make(tmp_path, monkeypatch):
    from studio import platforms

    w = _work(tmp_path, {"edit": _plan()})
    pid = os.getppid()  # alive, and not this process
    write_json(w / "history" / "live.json", {"make": {"status": "running", "pid": pid, "order": []}})
    monkeypatch.setattr(platforms, "command_line", lambda pid: "/usr/bin/some-other-program")
    assert history.live_state(w)["make"]["status"] == "stopped"
    monkeypatch.setattr(platforms, "command_line", lambda pid: "python -m studio make x")
    assert history.live_state(w)["make"]["status"] == "running"
