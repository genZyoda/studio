"""Privacy flags as grouped decisions, flag mode, export, and comments that reach an agent
(synthetic work folders only)."""

from __future__ import annotations

import json
import time

import pytest

from studio import cli, comment_hook, config, decisions, export, owner_requests, privacy_groups, review
from studio.privacy_rules import Rules
from studio.review_page import build, open_items, summary
from studio.steps.render import _settings, privacy_boxes
from studio.workdir import write_json

from .conftest import assert_mode, posix_only
from .test_review_page import _plan, _req, _work, server  # noqa: F401  (the server fixture)


def _flag(fid, kind, label, masked, t0, t1, box, severity="review"):
    return {
        "id": fid,
        "kind": kind,
        "label": label,
        "masked": masked,
        "severity": severity,
        "t0": t0,
        "t1": t1,
        "box": box,
        "frame": "000001.jpg",
        "samples": 1,
    }


def _with_flags(tmp_path, plan=None):
    w = _work(tmp_path, {"edit": plan or _plan()})
    flags = [
        _flag("f1", "url", "private or preview URL", "ht•••• (40 chars)", 1, 3, [10, 10, 200, 30]),
        _flag("f2", "url", "private or preview URL", "ht•••• (40 chars)", 10, 12, [10, 40, 200, 60]),
        _flag("f3", "url", "private or preview URL", "ht•••• (40 chars)", 20, 22, [10, 10, 200, 30]),
        _flag("f4", "email", "email address", "so•••• (20 chars)", 30, 33, [300, 300, 500, 320], "auto"),
        _flag("f5", "sensitive", "password", "", 40, 42, [50, 50, 120, 70]),
    ]
    write_json(w / "privacy" / "flags.json", {"version": 1, "screen_size": [1280, 720], "flags": flags})
    return w


def _flag_mode(monkeypatch, tmp_path, extra=""):
    cfg = tmp_path / "cfg.toml"
    cfg.write_text('privacy_mode = "flag"\n' + extra)
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))


# ----------------------------------------------------------------------------- grouping


def test_repeats_are_one_decision_riskiest_first(tmp_path):
    w = _with_flags(tmp_path)
    gs = privacy_groups.groups(w)
    assert [g["kind"] for g in gs] == ["email", "url", "sensitive"]  # riskiest first
    url = gs[1]
    assert url["count"] == 3 and sorted(url["flags"]) == ["f1", "f2", "f3"]
    assert url["title"] == "A private or preview URL" and url["decision"] is None
    assert gs[0]["risk"] == "high" and gs[2]["risk"] == "low"


def test_an_agent_flag_joins_scan_groups_and_adds_its_own_regions(tmp_path):
    w = _with_flags(tmp_path)
    key = privacy_groups.scan_key(
        {"kind": "url", "label": "private or preview URL", "masked": "ht•••• (40 chars)"}
    )
    write_json(
        w / "review" / "notes.json",
        {
            "flags": [
                {
                    "id": "worker-url",
                    "title": "Your worker URL",
                    "what": "in the address bar",
                    "why": "it's your back office",
                    "risk": "high",
                    "joins": [key],
                    "regions": [{"t0": 50, "t1": 55, "x": 0, "y": 0, "w": 300, "h": 40}],
                },
                {"title": "no regions and no joins: dropped"},
            ]
        },
    )
    gs = privacy_groups.groups(w)
    ids = [g["id"] for g in gs]
    assert "worker-url" in ids and len(gs) == 3  # the URL group became the agent's decision
    g = next(g for g in gs if g["id"] == "worker-url")
    assert g["count"] == 4 and g["title"] == "Your worker URL" and g["risk"] == "high"
    assert ids[0] == "worker-url"  # an agent's high risk ranks with the email


def test_private_terms_are_numbered_so_each_term_is_its_own_decision(tmp_path, monkeypatch):
    terms = tmp_path / "terms.txt"
    terms.write_text("# my terms\nAcmeCorp\n\n!Zorblax\n")
    rules = Rules.load(terms)
    assert [h.label for h in rules.classify("AcmeCorp and Zorblax")] == ["private term 1", "private term 2"]
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    assert (
        privacy_groups._title("private term", "private term 2", privacy_groups._term_names())
        == "Private term: “Zorblax”"
    )


# ----------------------------------------------------------------------------- what gets blurred


def test_blur_mode_keeps_the_old_defaults(tmp_path):
    w = _with_flags(
        tmp_path, _plan(privacy={"manual": [{"t0": 5, "t1": 6, "x": 0, "y": 0, "w": 50, "h": 50}]})
    )
    flags, regions = privacy_groups.blur_targets(w)
    assert {f["id"] for f in flags} == {"f1", "f2", "f3", "f4", "f5"}  # auto, and pending = blur
    assert regions == [{"t0": 5.0, "t1": 6.0, "x": 0, "y": 0, "w": 50, "h": 50}]
    assert not privacy_groups.uses_groups(w) and "blurs" not in _settings(w)  # old fingerprint


def test_flag_mode_blurs_only_what_the_owner_marks(tmp_path, monkeypatch):
    _flag_mode(monkeypatch, tmp_path)
    manual = {"t0": 5, "t1": 6, "x": 0, "y": 0, "w": 50, "h": 50}
    w = _with_flags(tmp_path, _plan(privacy={"manual": [manual]}))
    assert privacy_groups.blur_targets(w) == ([], [])  # nothing until decided, the email included
    gs = privacy_groups.groups(w)
    plan_group = next(g for g in gs if g["source"] == "plan")
    url = next(g for g in gs if g["kind"] == "url")
    decisions.save(
        w,
        {
            "flags": {url["id"]: "blur", plan_group["id"]: "blur"},
            "privacy": {"f2": "keep"},
            "blurs": [{"t0": 8, "t1": 9, "x": 400, "y": 400, "w": 40, "h": 40}],
        },
    )
    flags, regions = privacy_groups.blur_targets(w)
    # A group set to blur covers every sighting, even one an older choice left visible.
    assert {f["id"] for f in flags} == {"f1", "f2", "f3"}
    assert {(r["t0"], r["x"]) for r in regions} == {(5.0, 0), (8.0, 400)}  # the plan's box, the owner's box
    st = _settings(w)
    assert st["privacy_mode"] == "flag" and st["blurs"] == privacy_boxes(w, st)
    assert read_mirror(w)["groups"] == {url["id"]: "blur", plan_group["id"]: "blur"}


def test_a_tracked_agent_flag_replaces_the_scan_boxes_it_joins(tmp_path, monkeypatch):
    _flag_mode(monkeypatch, tmp_path)
    w = _with_flags(tmp_path)
    url = next(g for g in privacy_groups.groups(w) if g["kind"] == "url")
    # f1 (1-3 s) and f2 (10-12 s) are tracked; f3 (20-22 s) isn't, so it keeps its scan box.
    tight = [
        {"t0": 1, "t1": 1.5, "x": 8, "y": 12, "w": 196, "h": 16},
        {"t0": 1.5, "t1": 3, "x": 8, "y": 18, "w": 196, "h": 16},
        {"t0": 10, "t1": 12, "x": 8, "y": 45, "w": 196, "h": 12},
    ]
    flag = {"id": "url-tracked", "title": "The URL, tracked", "joins": [url["id"]], "regions": tight}
    write_json(w / "review" / "notes.json", {"flags": [flag | {"tracked": True}]})
    decisions.save(w, {"flags": {"url-tracked": "blur"}})
    flags, regions = privacy_groups.blur_targets(w)
    assert [f["id"] for f in flags] == ["f3"]
    assert [(r["t0"], r["y"]) for r in regions] == [(1.0, 12), (1.5, 18), (10.0, 45)]
    # A region elsewhere on screen at that time doesn't reach a sighting; a tight one does.
    off = [tight[0] | {"t1": 3, "x": 600}, tight[2]]
    write_json(w / "review" / "notes.json", {"flags": [flag | {"tracked": True, "regions": off}]})
    assert [f["id"] for f in privacy_groups.blur_targets(w)[0]] == ["f1", "f3"]
    word = [tight[0] | {"t1": 3, "x": 150, "w": 30}, tight[2]]
    write_json(w / "review" / "notes.json", {"flags": [flag | {"tracked": True, "regions": word}]})
    assert [f["id"] for f in privacy_groups.blur_targets(w)[0]] == ["f3"]
    # An explicit blur on one sighting keeps its scan box even where it's tracked.
    write_json(w / "review" / "notes.json", {"flags": [flag | {"tracked": True}]})
    decisions.save(w, {"flags": {"url-tracked": "blur"}, "privacy": {"f1": "blur"}})
    assert [f["id"] for f in privacy_groups.blur_targets(w)[0]] == ["f1", "f3"]
    # Without "tracked" the agent's regions add to the scan's boxes, as before.
    write_json(w / "review" / "notes.json", {"flags": [flag]})
    flags, regions = privacy_groups.blur_targets(w)
    assert {f["id"] for f in flags} == {"f1", "f2", "f3"} and len(regions) == 3
    # Kept, or still undecided in flag mode, the tracked regions aren't drawn, so an explicit
    # blur on one sighting still covers that sighting with the scan's box.
    write_json(w / "review" / "notes.json", {"flags": [flag | {"tracked": True}]})
    for group_choice in ({"url-tracked": "keep"}, {}):
        decisions.save(w, {"flags": group_choice, "privacy": {"f2": "blur"}})
        flags, regions = privacy_groups.blur_targets(w)
        assert [f["id"] for f in flags] == ["f2"] and regions == []
    # A track with holes isn't tracked: regions past the cap, or one the cleaner rejects.
    long = [{"t0": i / 30, "t1": (i + 1) / 30, "x": 8, "y": 12, "w": 196, "h": 16} for i in range(401)]
    bad = tight + [{"t0": 5, "t1": 4, "x": 8, "y": 12, "w": 196, "h": 16}]
    blip = tight + [{"t0": 2.996, "t1": 3.004, "x": 8, "y": 12, "w": 196, "h": 16}]  # rounds to 0 s
    for regs in (long, bad, blip):
        assert "tracked" not in privacy_groups.normalize_agent_flag(flag | {"tracked": True, "regions": regs})
    assert privacy_groups.normalize_agent_flag(flag | {"tracked": True, "regions": long[:400]})["tracked"]
    # "tracked" means nothing on a flag without regions of its own.
    assert "tracked" not in privacy_groups.normalize_agent_flag(
        {"title": "x", "joins": [url["id"]], "tracked": True}
    )


def read_mirror(w):
    return json.loads((w / "privacy" / "decisions.json").read_text())


def test_undecided_flags_block_export_and_show_in_needs_you(tmp_path, monkeypatch):
    _flag_mode(monkeypatch, tmp_path)
    w = _with_flags(tmp_path)
    m = build(w, with_states=False)
    assert [i["kind"] for i in open_items(m)].count("flag") == 3
    assert "3 × privacy flag" in summary(w, m)
    with pytest.raises(SystemExit, match="3 privacy flags are undecided"):
        export.run(w)
    decisions.save(w, {"flags": {g["id"]: "keep" for g in privacy_groups.groups(w)}})
    assert privacy_groups.undecided(w) == []
    assert not any("privacy" in b for b in export.blockers(w))
    assert open_items(build(w, with_states=False)) == []


def test_the_page_model_has_groups_cuts_and_term_names_only_for_the_owner(tmp_path, monkeypatch):
    terms = tmp_path / "terms.txt"
    terms.write_text("AcmeCorp\n")
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    w = _with_flags(
        tmp_path,
        _plan(cuts=[{"source_in": 30, "source_out": 40, "kind": "private", "why": "made-up reason"}]),
    )
    doc = json.loads((w / "privacy" / "flags.json").read_text())
    doc["flags"].append(_flag("f6", "private term", "private term 1", "", 44, 46, [5, 5, 60, 20]))
    write_json(w / "privacy" / "flags.json", doc)
    m = build(w, with_states=False)
    assert any(g["title"] == "Private term: “AcmeCorp”" for g in m["groups"])
    assert "AcmeCorp" not in (w / "privacy" / "flags.json").read_text()  # never stored with the flags
    assert m["cuts"] == [
        {
            "n": 0,
            "source_in": 30.0,
            "source_out": 40.0,
            "seconds": 10.0,
            "kind": "private",
            "why": "made-up reason",
            "prog": None,
        }
    ]
    assert m["flag_group"]["f1"] == m["flag_group"]["f2"]


# ----------------------------------------------------------------------------- comments


def test_comments_move_new_picked_up_done_with_a_reply(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    r = owner_requests.add(
        w,
        {
            "text": "tighten this",
            "item": "clip:c1",
            "clip_t": 3.25,
            "video_t": 63.2,
            "reply": "forged",
            "status": "done",
            "dispatched_at": "x",
        },
    )
    assert r["status"] == "new" and "reply" not in r and "dispatched_at" not in r and r["clip_t"] == 3.25
    assert owner_requests.mark_picked_up(w, [r["id"]]) == 1
    assert owner_requests.load(w)[0]["status"] == "picked_up"
    assert owner_requests.mark_done(w, [r["id"]], "Cut 2 s from the start") == 1
    done = owner_requests.load(w)[0]
    assert done["status"] == "done" and done["reply"] == "Cut 2 s from the start" and done["done_at"]
    old = owner_requests._clean_one({"text": "from before", "status": "handled"})
    assert old["status"] == "picked_up"
    assert owner_requests.remove(w, [r["id"]]) == 1 and owner_requests.load(w) == []


def test_done_needs_a_reply_on_the_command_line(tmp_path, capsys):
    w = _work(tmp_path, {"edit": _plan()})
    r = owner_requests.add(w, {"text": "one"})
    with pytest.raises(SystemExit, match="reply"):
        cli.main(["review", str(w.path), "--done", r["id"]])
    cli.main(["review", str(w.path), "--done", r["id"], "--reply", "did it"])
    assert owner_requests.load(w)[0]["reply"] == "did it"
    cli.main(["review", str(w.path), "--remove", r["id"]])
    assert owner_requests.load(w) == []


def test_a_sighting_blurred_on_its_own_stays_blurred_when_its_group_is_kept(tmp_path, monkeypatch):
    _flag_mode(monkeypatch, tmp_path)
    w = _with_flags(tmp_path)
    url = next(g for g in privacy_groups.groups(w) if g["kind"] == "url")
    decisions.save(w, {"flags": {url["id"]: "keep"}, "privacy": {"f2": "blur"}})
    assert {f["id"] for f in privacy_groups.blur_targets(w)[0]} == {"f2"}


@posix_only
def test_the_comment_command_runs_once_per_comment_with_ids_in_its_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_NO_COMMENT_HOOK", raising=False)
    out = tmp_path / "hook-out.txt"
    script = tmp_path / "hook.sh"
    script.write_text(
        f'#!/bin/sh\necho "$STUDIO_WORKDIR|$STUDIO_REQUEST_IDS|$STUDIO_REQUEST_COUNT" >> {out}\n'
    )
    script.chmod(0o755)
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f'review_on_comment = ["{script}"]\n')
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    w = _work(tmp_path, {"edit": _plan()})
    assert comment_hook.dispatch(w) == []  # nothing new
    a = owner_requests.add(w, {"text": "one"})
    b = owner_requests.add(w, {"text": "two"})
    assert comment_hook.dispatch(w) == [a["id"], b["id"]]
    assert comment_hook.dispatch(w) == []  # handed over once
    for _ in range(100):
        if out.exists() and out.read_text():
            break
        time.sleep(0.05)
    assert out.read_text().strip() == f"{w.path}|{a['id']} {b['id']}|2"
    assert_mode(w / "review" / "hook.log", 0o600)


def test_a_failing_command_hands_the_comments_back(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_NO_COMMENT_HOOK", raising=False)
    cfg = tmp_path / "cfg.toml"
    cfg.write_text('review_on_comment = ["/bin/sh", "-c", "exit 3"]\n')
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    w = _work(tmp_path, {"edit": _plan()})
    a = owner_requests.add(w, {"text": "one"})
    assert comment_hook.dispatch(w) == [a["id"]]
    for _ in range(100):
        if owner_requests.undispatched(w):
            break
        time.sleep(0.05)
    assert [r["id"] for r in owner_requests.undispatched(w)] == [a["id"]]
    assert "exited with 3" in (w / "review" / "hook.log").read_text()


def test_without_a_command_nothing_runs(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    owner_requests.add(w, {"text": "one"})
    assert comment_hook.command() is None and comment_hook.dispatch(w) == []
    assert owner_requests.undispatched(w)  # still waiting for a command


@pytest.mark.parametrize(
    "text,err",
    [
        ('privacy_mode = "sometimes"', "privacy_mode"),
        ("review_port = 80", "review_port"),
        ("review_on_comment = []", "review_on_comment"),
        ('review_idle_hours = "x"', "review_idle_hours"),
    ],
)
def test_new_settings_are_checked(tmp_path, monkeypatch, text, err):
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(text + "\n")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    with pytest.raises(SystemExit, match=err):
        config.user_settings()
    assert config.user_settings_quiet() == config.UserSettings()  # the server never breaks on it


def test_the_page_token_is_kept_owner_only(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    t = review.page_token(w)
    assert review.page_token(w) == t
    assert_mode(w / "review" / "token", 0o600)
    (w / "review" / "token").write_text("bad token!\n")
    assert review.page_token(w) != t


def test_server_comments_status_and_take_back(server, monkeypatch, tmp_path):  # noqa: F811
    w, port, token = server
    jar = f"{review_cookie(token)}={token}"
    origin = {"Cookie": jar, "Origin": f"http://127.0.0.1:{port}"}

    def post(path, obj):
        body = json.dumps(obj).encode()
        return _req(port, "POST", path, headers={**origin, "content-length": str(len(body))}, body=body)

    v0 = json.loads(_req(port, "GET", f"/api/version?token={token}")[2])["reqs"]
    status, _, body = post("/api/request", {"text": "louder here", "item": "video", "video_t": 12})
    assert status == 200
    rid = json.loads(body)["request"]["id"]
    v1 = json.loads(_req(port, "GET", f"/api/version?token={token}")[2])["reqs"]
    assert v1 != v0
    reqs = json.loads(_req(port, "GET", f"/api/requests?token={token}")[2])["requests"]
    assert [r["id"] for r in reqs] == [rid]
    owner_requests.mark_picked_up(w, [rid])
    assert post("/api/request/remove", {"id": rid})[0] == 400  # picked up: can't take it back
    r2 = json.loads(post("/api/request", {"text": "oops"})[2])["request"]["id"]
    assert post("/api/request/remove", {"id": r2})[0] == 200
    assert [r["id"] for r in owner_requests.load(w)] == [rid]


def review_cookie(token):
    import hashlib

    return "studio_review_" + hashlib.sha256(token.encode()).hexdigest()[:12]


def test_an_old_tab_for_another_video_is_refused(server):  # noqa: F811
    w, port, token = server
    # The browser holds this folder's cookie, but the tab is another video's, with its own token.
    hdr = {"Cookie": f"{review_cookie(token)}={token}", "Origin": f"http://127.0.0.1:{port}"}
    body = json.dumps({"text": "for the other video"}).encode()
    status = _req(
        port,
        "POST",
        "/api/request?token=other-video",
        headers={**hdr, "content-length": str(len(body))},
        body=body,
    )[0]
    assert status == 403 and owner_requests.load(w) == []
    assert _req(port, "GET", "/api/state", headers=hdr)[0] == 200  # the cookie alone still works


def test_take_back_leaves_a_comment_an_agent_picked_up(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    r = owner_requests.add(w, {"text": "one"})
    owner_requests.mark_picked_up(w, [r["id"]])
    assert owner_requests.remove(w, [r["id"]], only_new=True) == 0
    assert owner_requests.remove(w, [r["id"]]) == 1  # the agent's own --remove still works


def test_a_private_term_never_goes_into_a_comment_label():
    from pathlib import Path

    page = (Path(review.__file__).parent / "review_page.html").read_text()
    assert "a term from your private list" in page
    # Every comment box on a privacy group goes through gtell(), never the group's raw title.
    assert "'Privacy: '+g.title" not in page and "label.slice(0,200)" not in page.replace(
        "(it.group?gtell(it.group):label).slice(0,200)", ""
    )


def test_a_comment_handed_over_long_ago_and_never_picked_up_goes_again(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    r = owner_requests.add(w, {"text": "one"})
    owner_requests.mark_dispatched(w, [r["id"]])
    assert owner_requests.undispatched(w) == []
    doc = json.loads((w / "review" / "requests.json").read_text())
    doc["requests"][0]["dispatched_at"] = "2020-01-01T00:00:00+0000"  # its server stopped long ago
    (w / "review" / "requests.json").write_text(json.dumps(doc))
    assert [x["id"] for x in owner_requests.undispatched(w)] == [r["id"]]
    assert owner_requests.mark_dispatched(w, [r["id"]]) == 1
    assert owner_requests.undispatched(w) == []


def test_the_bookmark_port_moves_to_the_video_being_reviewed(tmp_path, monkeypatch):
    import socket
    import threading

    from studio import autoreview

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f"review_port = {port}\n")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    monkeypatch.setenv("STUDIO_ROOT", str(tmp_path))
    monkeypatch.setenv("STUDIO_NO_COMMENT_HOOK", "1")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _work(tmp_path / "a", {"edit": _plan()})
    b = _work(tmp_path / "b", {"edit": _plan()})
    # Both folders under one root, as on a real machine.
    root = tmp_path / "root"
    root.mkdir()
    (root / "a").symlink_to(a.path)
    (root / "b").symlink_to(b.path)
    monkeypatch.setenv("STUDIO_ROOT", str(root))
    threading.Thread(target=review.serve, args=(a,), kwargs={"open_browser": False}, daemon=True).start()
    for _ in range(100):
        if autoreview.live(a):
            break
        time.sleep(0.05)
    assert autoreview.live(a)["port"] == port
    threading.Thread(target=review.serve, args=(b,), kwargs={"open_browser": False}, daemon=True).start()
    for _ in range(100):
        info = autoreview.live(b)
        if info:
            break
        time.sleep(0.05)
    assert info["port"] == port and autoreview.live(a) is None


def test_a_stale_poll_never_hides_a_comment_just_saved():
    import re
    import shutil
    import subprocess
    from pathlib import Path

    page = (Path(review.__file__).parent / "review_page.html").read_text()
    assert "REQ=j.requests" not in page  # every list from the server goes through mergeReq
    node = shutil.which("node")
    if not node:
        pytest.skip("node isn't installed")
    code = "\n".join(
        re.search(p, page, re.S).group(0)
        for p in (
            r"const rkey=.*?;\n",
            r"const savedNow=.*?;\n",
            r"function mergeReq\(list\).*?localeCompare\(b\.at\|\|''\)\)\}",
        )
    )
    script = (
        code
        + """
let REQ=[];const a={id:'a',at:'1'},b={id:'b',at:'2'};
const stale=[a];
// save b: the server answers with [a, b]; the page then marks b as just saved
mergeReq([a,b]);savedNow.set(rkey(b),Date.now());
mergeReq(stale);  // an older poll answers after the save
const afterStale=REQ.map(r=>r.id).join();
// take b back: an older poll must not bring it back either
takenBack.add(rkey(b));savedNow.delete(rkey(b));mergeReq([a]);mergeReq([a,b]);
console.log(afterStale+'|'+REQ.map(r=>r.id).join());
"""
    )
    out = subprocess.run(
        [node, "-e", script.replace("const savedNow", "var savedNow")], capture_output=True, text=True
    )
    assert out.stdout.strip() == "a,b|a", out.stderr


def test_an_open_review_page_keeps_the_bookmark(tmp_path, monkeypatch):
    from studio import autoreview

    monkeypatch.setattr(autoreview, "holder", lambda root, port, mine: tmp_path)
    monkeypatch.setattr(autoreview, "live", lambda w: {"watching": True, "rev": "x"})
    stopped = []
    monkeypatch.setattr(autoreview, "stop", lambda w: stopped.append(w) or True)
    import socket
    import threading

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    port = s.getsockname()[1]
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f"review_port = {port}\n")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    monkeypatch.setenv("STUDIO_NO_COMMENT_HOOK", "1")
    w = _work(tmp_path, {"edit": _plan()})
    printed = []
    monkeypatch.setattr(review, "print", lambda *a, **k: printed.append(a[0]), raising=False)
    threading.Thread(
        target=review.serve, args=(w,), kwargs={"open_browser": False, "register": False}, daemon=True
    ).start()
    for _ in range(100):
        if any("token=" in p for p in printed):
            break
        time.sleep(0.05)
    s.close()
    assert stopped == [] and not any(f":{port}/" in p for p in printed if "token=" in p)


def test_a_busy_review_server_keeps_the_bookmark(tmp_path, monkeypatch):
    from studio import autoreview

    monkeypatch.setattr(autoreview, "holder", lambda root, port, mine: tmp_path)
    monkeypatch.setattr(autoreview, "live", lambda w: {"watching": False})  # no answer: busy, not gone
    stopped = []
    monkeypatch.setattr(autoreview, "stop", lambda w: stopped.append(w) or True)
    import socket
    import threading

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    port = s.getsockname()[1]
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f"review_port = {port}\n")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    monkeypatch.setenv("STUDIO_NO_COMMENT_HOOK", "1")
    w = _work(tmp_path, {"edit": _plan()})
    printed = []
    monkeypatch.setattr(review, "print", lambda *a, **k: printed.append(a[0]), raising=False)
    threading.Thread(
        target=review.serve, args=(w,), kwargs={"open_browser": False, "register": False}, daemon=True
    ).start()
    for _ in range(100):
        if any("token=" in p for p in printed):
            break
        time.sleep(0.05)
    s.close()
    assert stopped == []
