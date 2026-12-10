"""The review page and its decisions (synthetic work folders only)."""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import threading
import time

import pytest

from studio import config, decisions, steps
from studio.review_page import PAGE, build, open_items, page_html, summary, write_static
from studio.steps.prep import describe_files, init_work
from studio.workdir import Work, read_json, write_json

from .conftest import fake_words


def _work(tmp_path, plans: dict | None = None) -> Work:
    w = Work(tmp_path / "w")
    screen = tmp_path / "screen.mp4"
    screen.write_bytes(b"x" * 1000)
    write_json(w / "source.json", {"screen": str(screen), "duration": 60.0, "screen_size": [1280, 720]})
    for name, plan in (plans or {}).items():
        write_json(w / "plan" / f"{name}.json", plan)
    return w


def _plan(**extra) -> dict:
    return {
        "version": 1,
        "title": "Made-up video",
        "program": [{"type": "source", "name": "main", "ranges": [[0, 60]]}],
        **extra,
    }


# ----------------------------------------------------------------------------- decisions


def test_decisions_round_trip_and_junk_is_dropped(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    doc = {
        "edit": "auto",
        "thumbnail": {"file": "thumb02.jpg", "text": "A line"},
        "clips": {"teaser": "drop", "intro": "keep", "bad": "maybe", "../x": "drop"},
        "checks": {"c123": "ok", "c456": "fix"},
        "notes": {"c456": "say it slower", "c789": 5},
        "blurs": [{"check": "c1", "t0": 1, "t1": 4, "x": 10, "y": 20, "w": 100, "h": 50}, {"t0": "x"}],
        "privacy": {"f1": "keep", "f2": "blur", "f3": "nope"},
        "edit_extra": "ignored",
    }
    saved = decisions.save(w, doc)
    back = decisions.load(w)
    assert back == saved
    assert back["edit"] == "auto"
    assert back["thumbnail"] == {"file": "thumb02.jpg", "text": "A line"}
    assert back["clips"] == {"teaser": "drop", "intro": "keep"}
    assert back["checks"] == {"c123": "ok", "c456": "fix"}
    assert back["notes"] == {"c456": "say it slower"}
    assert back["blurs"] == [{"check": "c1", "t0": 1.0, "t1": 4.0, "x": 10, "y": 20, "w": 100, "h": 50}]
    assert back["privacy"] == {"f1": "keep", "f2": "blur"}
    assert "edit_extra" not in back
    # The render's own file follows the privacy choices.
    assert read_json(w / "privacy" / "decisions.json") == {
        "version": 1,
        "flags": {"f1": "keep", "f2": "blur"},
    }
    for bad in ("../edit", "draft", "Edit Two", "", None, 3):
        assert "edit" not in decisions.clean({"edit": bad})
    assert "thumbnail" not in decisions.clean({"thumbnail": {"file": "../../etc/x.jpg"}})


def test_privacy_choices_made_before_the_review_page_still_count(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "privacy" / "decisions.json", {"version": 1, "flags": {"old": "keep", "both": "keep"}})
    write_json(decisions.path(w), {"version": 1, "privacy": {"both": "blur"}})
    assert decisions.load(w)["privacy"] == {"old": "keep", "both": "blur"}


def test_an_old_work_folder_reads_as_nothing_decided(tmp_path):
    plan = _plan(
        privacy={"pending": "blur", "manual": [{"t0": 1, "t1": 2, "x": 0, "y": 0, "w": 40, "h": 40}]}
    )
    w = _work(tmp_path, {"edit": plan})
    assert decisions.load(w) == {"version": 1}
    assert w.plan_name == "edit" and w.plan_path == w / "plan" / "edit.json"
    assert w.plan == plan
    decisions.sync_privacy(w)
    assert not (w / "privacy" / "decisions.json").exists()  # the render fingerprint stays as it was
    # Steps list the same files as before, so nothing becomes stale.
    assert w / "plan" / "edit.json" in steps.get("timeline").inputs(w)
    assert [p for p in steps.get("kit").optional_inputs(w) if p.exists()] == [w / "plan" / "edit.json"]
    m = build(w, with_states=False)
    assert open_items(m) == []
    assert "Nothing needs you" in summary(w, m)
    assert write_static(w, m).exists()


# ----------------------------------------------------------------------------- the chosen edit


def test_the_chosen_edit_renders_with_the_owners_settings(tmp_path):
    mine = {"t0": 1, "t1": 2, "x": 0, "y": 0, "w": 40, "h": 40}
    theirs = {"t0": 5, "t1": 6, "x": 10, "y": 10, "w": 40, "h": 40}
    edit = _plan(privacy={"pending": "blur", "manual": [mine]}, output={"file": "mine.mp4"})
    auto = _plan(title="Auto", privacy={"pending": "blur", "manual": [theirs]})
    w = _work(tmp_path, {"edit": edit, "auto": auto, "draft": _plan(title="Draft")})
    write_json(w / "plan" / "auto.prev.json", _plan())
    assert decisions.candidates(w) == ["edit", "auto"]
    decisions.save(w, {"edit": "auto"})
    assert w.plan_name == "auto" and w.plan_path == w / "plan" / "auto.json"
    p = w.plan
    assert p["title"] == "Auto"
    assert p["output"] == {"file": "mine.mp4"}  # an owner setting the candidate doesn't set
    assert p["privacy"]["manual"] == [theirs, mine]  # never unblur what the owner blurred
    assert steps.get("timeline").inputs(w)[1] == w / "plan" / "auto.json"
    # A pick of a plan that isn't there falls back to edit.
    decisions.save(w, {"edit": "gone"})
    assert w.plan_name == "edit"


def test_a_drawn_blur_joins_the_plans_manual_blurs(tmp_path):
    w = _work(tmp_path, {"edit": _plan(privacy={"pending": "blur"})})
    decisions.save(
        w,
        {
            "checks": {"c1": "blurred"},
            "blurs": [{"check": "c1", "t0": 3, "t1": 9, "x": 5, "y": 6, "w": 70, "h": 80}],
        },
    )
    assert w.plan["privacy"]["manual"] == [{"t0": 3.0, "t1": 9.0, "x": 5, "y": 6, "w": 70, "h": 80}]


def test_checks_come_from_the_plan_and_from_notes(tmp_path):
    plan = _plan(
        checks=[{"kind": "listen", "source_in": 10, "source_out": 20, "note": "Is the number right?"}]
    )
    w = _work(tmp_path, {"edit": plan})
    write_json(
        decisions.notes_path(w),
        {
            "checks": [
                {"kind": "privacy", "source_in": 30, "note": "A made-up planner is on screen", "by": "agent"},
                {"kind": "shout", "source_in": 1, "note": "bad kind"},
                {"kind": "check", "source_in": 999, "note": "outside the recording"},
            ]
        },
    )
    cs = decisions.checks(w)
    assert [(c["kind"], c["source_in"], c["source_out"]) for c in cs] == [
        ("listen", 10, 20),
        ("privacy", 30, 36),
    ]
    assert cs[1]["by"] == "agent" and cs[0]["id"] != cs[1]["id"]
    assert decisions.checks(w)[0]["id"] == cs[0]["id"]  # stable across reads


# ----------------------------------------------------------------------------- what needs the owner


def test_needs_you_counts_open_decisions(tmp_path):
    w = _work(
        tmp_path,
        {
            "edit": _plan(checks=[{"kind": "listen", "source_in": 10, "note": "Listen here"}]),
            "auto": _plan(title="Auto"),
        },
    )
    write_json(
        w / "privacy" / "flags.json",
        {
            "version": 1,
            "screen_size": [1280, 720],
            "frames_read": 3,
            "flags": [
                {"id": f"f{i}", "kind": "private term", "label": "a term", "masked": "", "severity": sev,
                 "t0": i, "t1": i + 1, "box": [0, 0, 10, 10], "frame": "000001.jpg"}
                for i, sev in enumerate(["review", "review", "auto"])
            ],
        },
    )  # fmt: skip
    write_json(w / "thumbs" / "thumbnails.json", {"thumbnails": [{"file": "thumb01.jpg", "text": "One"}, {"file": "thumb02.jpg", "text": "Two"}]})  # fmt: skip
    for f in ("thumb01.jpg", "thumb02.jpg"):
        (w / "thumbs" / f).write_bytes(b"\xff\xd8fake")
    m = build(w, with_states=False)
    kinds = [i["kind"] for i in open_items(m)]
    assert kinds == ["flag", "listen", "edit", "thumbnail"]
    assert "4 things need you" in summary(w, m)
    cid = m["checks"][0]["id"]
    decisions.save(
        w,
        {
            "privacy": {"f0": "blur", "f1": "keep"},
            "checks": {cid: "ok"},
            "edit": "auto",
            "thumbnail": {"file": "thumb02.jpg", "text": "Two"},
        },
    )
    m = build(w, with_states=False)
    assert open_items(m) == []
    # A pick that no longer matches the pictures lapses.
    write_json(w / "thumbs" / "thumbnails.json", {"thumbnails": [{"file": "thumb01.jpg", "text": "New"}, {"file": "thumb02.jpg", "text": "Other"}]})  # fmt: skip
    assert [i["kind"] for i in open_items(build(w, with_states=False))] == ["thumbnail"]


def test_the_page_loads_nothing_from_outside(tmp_path):
    w = _work(tmp_path, {"edit": _plan(youtube={"titles": ["A"], "description": "d", "tags": ["t"]})})
    page = page_html(build(w, with_states=False), nonce="abc")
    for text in (PAGE, page):
        assert "http://" not in text and "https://" not in text
        assert not re.search(r"""(?i)(src|href)\s*=\s*["']?\s*//""", text)
        assert "@import" not in text and "url(" not in text
    assert page.count('nonce="abc"') == 2  # the style and the script


def test_agent_text_cannot_close_the_data_tag(tmp_path):
    w = _work(tmp_path, {"edit": _plan(title="</script><script>alert(1)</script>")})
    page = page_html(build(w, with_states=False))
    data = page.split('<script id="data" type="application/json">')[1].split("</script>")[0]
    assert "<" not in data and json.loads(data.replace("\\u003c", "<"))["title"].startswith("</script>")


# ----------------------------------------------------------------------------- the server


@pytest.fixture
def server(tmp_path):
    from studio import review

    w = _work(tmp_path, {"edit": _plan(), "auto": _plan(title="Auto")})
    (w / "clips").mkdir()
    (w / "clips" / "a-16x9.mp4").write_bytes(b"v" * 100)
    started, printed = {}, []
    orig = review.ThreadingHTTPServer

    class Capture(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            started["srv"] = self

    review.ThreadingHTTPServer = Capture
    review.print = lambda *a, **k: printed.append(a[0])  # type: ignore[attr-defined]
    threading.Thread(target=review.serve, args=(w,), kwargs={"open_browser": False}, daemon=True).start()
    for _ in range(100):
        if printed:
            break
        time.sleep(0.05)
    review.ThreadingHTTPServer = orig
    del review.print
    port = started["srv"].server_address[1]
    yield w, port, printed[0].split("token=")[1].split()[0]
    started["srv"].shutdown()


def _cookie_name(token):
    import hashlib

    return "studio_review_" + hashlib.sha256(token.encode()).hexdigest()[:12]


def _req(port, method, path, host=None, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def test_server_refuses_a_bad_token_or_host_everywhere(server):
    w, port, token = server
    for path in ("/", "/api/state", "/media/video", "/media/screen", "/f/clips/a-16x9.mp4"):
        assert _req(port, "GET", path)[0] == 403, path
        assert _req(port, "GET", f"{path}?token=wrong")[0] == 403, path
        assert _req(port, "GET", f"{path}?token={token}", host=f"evil.example:{port}")[0] == 403, path
        assert _req(port, "GET", path, headers={"Cookie": f"{_cookie_name(token)}=wrong"})[0] == 403, path
    assert _req(port, "POST", "/api/state", body=b"{}", headers={"content-length": "2"})[0] == 403
    assert not decisions.path(w).exists()


def test_server_serves_the_page_and_saves_decisions(server):
    w, port, token = server
    status, headers, body = _req(port, "GET", f"/?token={token}")
    assert status == 200
    nonce = re.search(r"'nonce-([^']+)'", headers["content-security-policy"]).group(1)
    assert f'<script nonce="{nonce}">' in body.decode()
    assert "default-src 'none'" in headers["content-security-policy"]
    jar = headers["set-cookie"].split(";")[0]
    assert _req(port, "GET", "/f/clips/a-16x9.mp4", headers={"Cookie": jar})[0] == 200
    assert _req(port, "GET", "/f/clips/..%2Fsource.json", headers={"Cookie": jar})[0] == 404
    assert _req(port, "GET", "/f/plan/edit.json", headers={"Cookie": jar})[0] == 404
    payload = json.dumps({"edit": "auto", "clips": {"a": "drop"}}).encode()
    # Another site can't post, even with the cookie.
    bad = {"Cookie": jar, "Origin": "http://evil.example", "content-length": str(len(payload))}
    assert _req(port, "POST", "/api/state", headers=bad, body=payload)[0] == 403
    good = {"Cookie": jar, "Origin": f"http://127.0.0.1:{port}", "content-length": str(len(payload))}
    status, _, body = _req(port, "POST", "/api/state", headers=good, body=payload)
    assert status == 200 and json.loads(body)["active_plan"] == "auto"
    assert read_json(decisions.path(w))["clips"] == {"a": "drop"}
    assert w.plan_name == "auto"


# ----------------------------------------------------------------------------- make applies them


def test_plan_check_validates_checks_and_reports_review_choices(tmp_path, capsys):
    from studio import cli

    w = _work(tmp_path, {"edit": _plan(clips=[{"name": "teaser", "source_in": 10, "source_out": 25}])})
    fake_words(w / "transcript" / "words.json")
    decisions.save(w, {"clips": {"teaser": "drop", "gone": "drop"}, "privacy": {"f": "blur"}})
    draft = _plan(
        clips=[{"name": "teaser", "source_in": 10, "source_out": 25, "hook": "h", "why": "w", "post": "p"}],
        checks=[{"kind": "listen", "source_in": 5, "note": "Check the number"}],
    )
    write_json(w / "plan" / "draft.json", draft)
    cli.main(["plan", str(w.path), "--check"])
    out = capsys.readouterr().out
    assert "clip 'teaser' stays dropped" in out and "'gone' was dropped" in out and "1 privacy choice" in out
    assert read_json(w / "plan" / "edit.json")["checks"][0]["source_out"] == 11.0
    write_json(w / "plan" / "draft.json", {**draft, "checks": [{"kind": "listen", "note": "no time"}]})
    with pytest.raises(SystemExit):
        cli.main(["plan", str(w.path), "--check"])
    assert "checks[0]: needs source_in" in capsys.readouterr().out


def _has_videotoolbox() -> bool:
    try:
        out = subprocess.run(
            [config.tools().ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True
        )
    except (OSError, SystemExit):
        return False
    return "h264_videotoolbox" in out.stdout


def test_make_respects_a_dropped_clip_and_the_chosen_thumbnail(recording, studio_root):
    if not _has_videotoolbox():
        pytest.skip("needs ffmpeg with VideoToolbox (macOS)")
    w = Work(studio_root / "picks")
    init_work(w, describe_files(recording["screen"], recording["camera"], recording["mic"], name="picks"))
    write_json(
        w / "plan" / "edit.json",
        {
            **_plan(),
            "program": [{"type": "source", "name": "main", "ranges": [[0, w.source["duration"]]]}],
            "privacy": {"skip": True},
            "camera": False,
            "clips": [
                {"name": "one", "source_in": 1, "source_out": 3.5, "post": "first"},
                {"name": "two", "source_in": 5, "source_out": 7.5, "post": "second", "vertical": False},
            ],
            "thumbnails": [{"source_time": 2, "text": "Alpha"}, {"source_time": 6, "text": "Beta"}],
        },
    )
    fake_words(w / "transcript" / "words.json")
    steps.run_step(w, "prep-audio")
    w.mark_done("transcribe", steps.state(w, "transcribe")[1], [w / "transcript" / "words.json"], {})
    write_json(w / "cut" / "speech.json", {"speech": [[0, w.source["duration"]]]})
    w.mark_done("silence", steps.state(w, "silence")[1], [w / "cut" / "speech.json"], {})
    for name in ("timeline", "audio", "captions", "render", "clips", "thumbnails", "kit"):
        steps.run_step(w, name)
    assert [c["name"] for c in read_json(w / "clips" / "clips.json")["clips"]] == ["one", "two"]
    assert not (w / "kit" / "thumbnail.jpg").exists()
    assert "none picked yet" in (w / "kit" / "upload-kit.md").read_text()

    decisions.save(w, {"clips": {"one": "drop"}, "thumbnail": {"file": "thumb02.jpg", "text": "Beta"}})
    assert steps.state(w, "clips")[0] == "stale" and steps.state(w, "kit")[0] == "stale"
    assert steps.state(w, "render")[0] == "done"  # review choices never re-render the video
    two_before = (w / "clips" / "two-16x9.mp4").stat().st_mtime_ns
    for name in ("clips", "kit"):
        steps.run_step(w, name)
    assert [c["name"] for c in read_json(w / "clips" / "clips.json")["clips"]] == ["two"]
    assert not (w / "clips" / "one-16x9.mp4").exists() and (w / "clips" / "dropped" / "one-16x9.mp4").exists()
    assert (w / "clips" / "two-16x9.mp4").stat().st_mtime_ns == two_before  # reused, not re-encoded
    kit = (w / "kit" / "upload-kit.md").read_text()
    assert "### one" not in kit and "### two" in kit
    assert (w / "kit" / "thumbnail.jpg").read_bytes() == (w / "thumbs" / "thumb02.jpg").read_bytes()
    assert read_json(w / "kit" / "kit.json")["thumbnail"] == "thumb02.jpg"

    # Keeping it again brings the parked files back without encoding them again.
    parked_at = (w / "clips" / "dropped" / "one-16x9.mp4").stat().st_mtime_ns
    decisions.save(w, {"clips": {"one": "keep"}, "thumbnail": {"file": "thumb02.jpg", "text": "Beta"}})
    steps.run_step(w, "clips")
    assert [c["name"] for c in read_json(w / "clips" / "clips.json")["clips"]] == ["one", "two"]
    assert (w / "clips" / "one-16x9.mp4").stat().st_mtime_ns == parked_at  # moved back, not re-encoded
    assert "parked" not in read_json(w / "clips" / "clips.json")

    m = build(w)
    assert (
        m["rendered_plan"] == "edit"
        and m["video"]["exists"]
        and m["video"]["captions_vtt"].startswith("WEBVTT")
    )
    assert [c["name"] for c in m["clips"]] == ["one", "two"] and len(m["thumbnails"]) == 2
    assert open_items(m) == []


def test_switching_edits_never_unblurs(tmp_path):
    m1 = {"t0": 1, "t1": 2, "x": 0, "y": 0, "w": 40, "h": 40}
    m2 = {"t0": 5, "t1": 6, "x": 10, "y": 10, "w": 40, "h": 40}
    edit = _plan(privacy={"pending": "blur", "manual": [m1]})
    w = _work(
        tmp_path, {"edit": edit, "auto": _plan(privacy={"pending": "keep"}), "bare": _plan(privacy=None)}
    )
    decisions.save(w, {"edit": "auto"})
    assert w.plan["privacy"] == {"pending": "blur", "manual": [m1]}  # the candidate's "keep" loses
    decisions.save(w, {"edit": "bare"})
    assert w.plan["privacy"]["manual"] == [m1] and w.plan["privacy"].get("pending", "blur") == "blur"
    # A blur added by hand to the candidate stays when the owner goes back to edit.
    write_json(w / "plan" / "auto.json", _plan(privacy={"pending": "keep", "manual": [m2]}))
    decisions.save(w, {"edit": "edit"})
    assert w.plan["privacy"]["manual"] == [m1, m2] and w.plan["privacy"]["pending"] == "blur"
    # Every plan leaving pending flags visible is the one way they stay visible.
    for n in ("edit", "auto", "bare"):
        write_json(w / "plan" / f"{n}.json", _plan(privacy={"pending": "keep"}))
    assert w.plan["privacy"]["pending"] == "keep"


def test_a_long_clip_name_can_be_dropped(tmp_path):
    from studio.steps.clips import _clips, c_name

    long = "Why the queue finally drains on its own once the retry budget is spent and backoff kicks in"
    clip = {"name": long, "source_in": 1, "source_out": 9}
    w = _work(tmp_path, {"edit": _plan(clips=[clip, {"name": "!!!", "source_in": 10, "source_out": 19}])})
    assert (
        c_name(clip, 0) == re.sub(r"[^a-z0-9]+", "-", long.lower()) and c_name({"name": "!!!"}, 1) == "clip2"
    )
    decisions.save(w, {"clips": {c_name(clip, 0): "drop", "clip2": "drop"}})
    assert _clips(w) == []


def test_only_the_thumbnail_pick_makes_the_kit_stale(tmp_path):
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "thumbs" / "thumbnails.json", {"thumbnails": [{"file": "thumb01.jpg", "text": "One"}]})
    kit = steps.get("kit")
    before = kit.params(w)
    decisions.save(w, {"checks": {"c1": "ok"}, "notes": {"c1": "fine"}, "privacy": {"f": "blur"}})
    assert kit.params(w) == before is None
    assert w / "review" / "decisions.json" not in kit.optional_inputs(w)
    decisions.save(w, {"thumbnail": {"file": "thumb01.jpg", "text": "One"}})
    assert kit.params(w) == {"thumbnail": {"file": "thumb01.jpg", "text": "One"}}


def test_a_candidate_without_privacy_inherits_edits_and_bad_blurs_are_ignored(tmp_path):
    edit = _plan(
        privacy={"pending": "keep", "manual": [{"t0": 1, "t1": 2, "x": 0, "y": 0, "w": 40, "h": 40}]}
    )
    w = _work(tmp_path, {"edit": edit, "auto": _plan(), "broken": _plan(privacy={"manual": "oops"})})
    decisions.save(w, {"edit": "auto"})
    priv = w.plan["privacy"]
    assert priv["manual"] == edit["privacy"]["manual"]  # nothing from the broken plan
    assert priv["pending"] == "blur"  # the broken plan doesn't say keep, so pending stays blurred
    (w / "plan" / "broken.json").unlink()
    assert w.plan["privacy"]["pending"] == "keep"  # every plan (auto through edit's) says keep


def test_a_redrawn_picked_thumbnail_makes_the_kit_stale(tmp_path):
    """Thumbnails redrawn with the same list (same files, same words) still refresh kit/thumbnail.jpg."""
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "cut" / "timeline.json", {"duration": 60.0, "segments": []})
    write_json(w / "thumbs" / "thumbnails.json", {"thumbnails": [{"file": "thumb01.jpg", "text": "One"}]})
    (w / "thumbs" / "thumb01.jpg").write_bytes(b"old picture")
    kit = steps.get("kit")
    unpicked = kit.optional_inputs(w)
    assert w / "thumbs" / "thumb01.jpg" not in unpicked  # no pick: the pictures don't matter
    decisions.save(w, {"thumbnail": {"file": "thumb01.jpg", "text": "One"}})
    _, before = steps.state(w, "kit")
    (w / "thumbs" / "thumb01.jpg").write_bytes(b"new picture, same name and words")
    _, after = steps.state(w, "kit")
    assert before != after
