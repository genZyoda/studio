"""Cap's own transcript, summary and chapters, and the taste dataset (synthetic data only;
wrangler is a fake script that records what it was given)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import urllib.error

import pytest

from studio import cap, cli, decisions, owner_requests, taste
from studio.planning import _cap_section
from studio.steps.kit import chapters as kit_chapters
from studio.workdir import Work, write_json

from .conftest import assert_mode
from .test_review_page import _plan, _work

# ----------------------------------------------------------------------------- Cap


def _share_page(owner="ownerAAAA1", video="videoBBBB2", summary="A made-up summary; it's short.") -> str:
    row = summary.encode()
    flight = (
        '0:["x"]\n2:{"video":{"metadata":{"aiTitle":"Made-up title","summary":"$3f",'
        '"chapters":[{"start":0,"title":"Intro"},{"start":30,"title":"Demo"},{"start":99,"title":"Past the end"}]}}}\n'
        f"3f:T{len(row):x},{summary}"
    )
    return (
        f'<html><video src="https://v.cap.so/{owner}/{video}/result.mp4"></video>'
        f"<script>self.__next_f.push([1,{json.dumps(flight)}])</script></html>"
    )


VTT = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.500\nHello there,\n\n2\n00:00:31.000 --> 00:00:33.000\nthis is the demo.\n"


def _take(tmp_path, name, link):
    d = tmp_path / "cap" / name
    d.mkdir(parents=True)
    write_json(d / "recording-meta.json", {"sharing": {"id": "x", "link": link} if link else None})
    return d


def test_the_share_page_gives_ids_title_summary_and_chapters():
    page = cap.parse_share(_share_page())
    assert page["owner"] == "ownerAAAA1" and page["video"] == "videoBBBB2"
    assert page["title"] == "Made-up title" and page["summary"] == "A made-up summary; it's short."
    assert [c["title"] for c in page["chapters"]] == ["Intro", "Demo", "Past the end"]
    assert cap.parse_share("<html>nothing here</html>") == {}


def test_joined_takes_land_on_the_source_timeline_and_unshared_ones_fall_back(tmp_path, monkeypatch):
    a = _take(tmp_path, "one.cap", "https://cap.so/s/abcdef123")
    _take(tmp_path, "two.cap", None)
    w = _work(tmp_path, {"edit": _plan()})
    (tmp_path / "offsets.json").write_text(
        json.dumps(
            [
                {"take": str(a), "offset": 0.0, "duration": 60.0},
                {"take": str(tmp_path / "cap" / "two.cap"), "offset": 60.0, "duration": 40.0},
            ]
        )
    )
    asked = []

    def get(url):
        asked.append(url)
        return VTT if url.endswith("transcription.vtt") else _share_page()

    doc = cap.fetch(w, get)
    assert asked == ["https://cap.so/s/abcdef123", "https://v.cap.so/ownerAAAA1/videoBBBB2/transcription.vtt"]
    one, two = doc["takes"]
    assert one["shared"] and one["cues"] == 2 and [c["title"] for c in one["chapters"]] == ["Intro", "Demo"]
    assert not two["shared"] and "never shared" in two["reason"]
    assert doc["shared"] == 1
    assert "00:00:31.000 --> 00:00:33.000" in (w / "cap" / "transcript.vtt").read_text()
    for f in ("cap.json", "transcript.vtt", "summary.md"):
        assert_mode(w / "cap" / f, 0o600)
    assert_mode(w / "cap", 0o700)
    assert cap.chapters(w) == [{"source_time": 0.0, "title": "Intro"}, {"source_time": 30.0, "title": "Demo"}]
    assert cap.description(w) == "A made-up summary; it's short."


def test_a_second_take_is_offset(tmp_path):
    _take(tmp_path, "one.cap", None)
    b = _take(tmp_path, "two.cap", "https://cap.so/s/abcdef123")
    w = _work(tmp_path, {"edit": _plan()})
    (tmp_path / "offsets.json").write_text(
        json.dumps([{"take": str(tmp_path / "cap" / "one.cap"), "offset": 0, "duration": 100},
                    {"take": str(b), "offset": 100.0, "duration": 60}])
    )  # fmt: skip
    cap.fetch(w, lambda u: VTT if u.endswith(".vtt") else _share_page())
    assert [c["source_time"] for c in cap.chapters(w)] == [100.0, 130.0]


def test_offline_or_a_strange_link_changes_nothing(tmp_path):
    _take(tmp_path, "one.cap", "https://evil.example/s/abcdef123")
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "source.json", {**w.source, "origin": str(tmp_path / "cap" / "one.cap")})
    assert cap.fetch(w)["takes"][0]["reason"] == "never shared from Cap"  # only cap.so share links
    write_json(
        tmp_path / "cap" / "one.cap" / "recording-meta.json",
        {"sharing": {"link": "https://cap.so/s/abcdef123"}},
    )

    def offline(url):
        raise urllib.error.URLError("no network")

    take = cap.fetch(w, offline)["takes"][0]
    assert not take["shared"] and "couldn't reach Cap" in take["reason"]
    assert cap.load(w) is None and cap.chapters(w) == [] and cap.description(w) == ""


def test_the_plan_request_and_kit_start_from_caps_draft(tmp_path):
    section = "\n".join(
        _cap_section([{"shared": True, "offset": 60, "title": "T", "summary": "S", "chapters": [{"source_time": 61, "title": "C"}]}])
    )  # fmt: skip
    assert "## Cap's own draft" in section and "- [61] C" in section and "never from these" in section
    assert _cap_section([{"shared": False}]) == []
    a = _take(tmp_path, "one.cap", "https://cap.so/s/abcdef123")
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "source.json", {**w.source, "origin": str(a)})
    cap.fetch(w, lambda u: VTT if u.endswith(".vtt") else _share_page())
    tl = {"items": [{"type": "source", "name": "main", "segments": [{"src_start": 0, "src_end": 60, "prog_start": 0}]}],
          "duration": 60}  # fmt: skip
    assert [t for _, t in kit_chapters(w, tl)] == ["Intro", "Demo"]


# ----------------------------------------------------------------------------- taste


@pytest.fixture
def fake_db(tmp_path, monkeypatch):
    """taste_db set, wrangler a script that runs each SQL file into a local SQLite file."""
    if sys.platform == "win32":
        pytest.skip("the fake wrangler is a shebang script")
    db = tmp_path / "fake-d1.sqlite"
    calls = tmp_path / "calls.txt"
    script = tmp_path / "wrangler"
    script.write_text(
        f"""#!{__import__("sys").executable}
import sqlite3, sys, json, os
args = sys.argv[1:]
open({str(calls)!r}, "a").write(" ".join(a if not a.endswith(".sql") else "<file>" for a in args) + " logs=" + os.environ.get("WRANGLER_WRITE_LOGS", "unset") + "\\n")
if os.environ.get("FAKE_OFFLINE"):
    print("fetch failed", file=sys.stderr); sys.exit(1)
con = sqlite3.connect({str(db)!r})
con.execute("PRAGMA foreign_keys = ON")
if "--file" in args:
    con.executescript(open(args[args.index("--file") + 1]).read()); con.commit()
else:
    cur = con.execute(args[args.index("--command") + 1])
    cols = [c[0] for c in cur.description]
    print(json.dumps([{{"results": [dict(zip(cols, r)) for r in cur.fetchall()], "success": True}}]))
"""
    )
    script.chmod(0o755)
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(f'taste_db = "studio-taste-test"\ntaste_wrangler = "{script}"\n')
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    monkeypatch.setenv("STUDIO_ROOT", str(tmp_path / "root"))
    return db, calls


def _taste_work(tmp_path):
    plan = _plan(
        cuts=[{"source_in": 10, "source_out": 14, "kind": "retake", "why": "said it twice"}],
        clips=[{"name": "hook", "source_in": 20, "source_out": 40, "post": "a post"}],
        chapters=[{"title": "Start", "source_time": 0}, {"title": "Middle", "source_time": 30}],
    )
    w = _work(tmp_path, {"edit": plan})
    write_json(
        w / "transcript" / "words.json",
        {"segments": [{"words": [{"start": 10.2, "end": 10.6, "word": " again"}, {"start": 21, "end": 21.4, "word": " look"}]}]},
    )  # fmt: skip
    return w


def test_sql_literals_are_safe():
    assert taste.literal("it's; -- x") == "'it''s; -- x'"
    assert (
        taste.literal(None) == "NULL"
        and taste.literal(1.5) == "1.5"
        and taste.literal(float("nan")) == "NULL"
    )
    assert taste.literal("a\x00b") == "'ab'"
    with pytest.raises(KeyError):
        taste.statement({"op": "upsert", "table": "sqlite_master", "row": {}})


def test_sync_upserts_with_stable_ids_and_deletes_what_was_taken_back(tmp_path, fake_db):
    db, calls = fake_db
    w = _taste_work(tmp_path)
    r = owner_requests.add(w, {"text": "Bring this cut back: it's the good take", "item": "cut:0"})
    decisions.save(w, {"clips": {"hook": "drop"}})
    first = taste.sync(w)
    assert first["error"] is None and first["sent"] == first["queued"] > 0 and taste.pending() == 0
    con = sqlite3.connect(db)
    kinds = sorted(k for (k,) in con.execute("SELECT kind FROM proposals"))
    assert kinds.count("cut") == 1 and kinds.count("clip") == 1 and kinds.count("chapter") == 2
    cut_tr = con.execute("SELECT transcript, reason FROM proposals WHERE kind='cut'").fetchone()
    assert cut_tr == ("again", "said it twice")
    verdicts = dict(con.execute("SELECT item, verdict FROM decisions"))
    assert verdicts == {"cut:0": "bring_back", "clip:hook": "drop"}
    joined = con.execute(
        "SELECT p.kind FROM decisions d JOIN proposals p ON p.id = d.proposal_id WHERE d.item='cut:0'"
    ).fetchone()
    assert joined == ("cut",)
    assert con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ("1",)
    # Nothing changed: nothing is sent again. A re-sync with --full upserts, never duplicates.
    assert taste.sync(w)["queued"] == 0
    n = con.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    taste.sync(w, full=True)
    assert con.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == n
    # Done with a reply: an outcome. Taken back: gone.
    owner_requests.mark_done(w, [r["id"]], "Restored the cut")
    taste.sync(w)
    assert con.execute("SELECT result FROM outcomes").fetchone() == ('{"reply": "Restored the cut"}',)
    owner_requests.remove(w, [r["id"]])
    taste.sync(w)
    assert con.execute("SELECT COUNT(*) FROM decisions WHERE source='comment'").fetchone() == (0,)
    assert con.execute("SELECT COUNT(*) FROM outcomes").fetchone() == (0,)
    for p in (taste.home(), taste.home() / "queue.jsonl", taste.home() / "state"):
        assert stat.S_IMODE(os.stat(p).st_mode) in (0o700, 0o600)
    assert "--remote" in calls.read_text() and "studio-taste-test" in calls.read_text()
    assert (
        "logs=unset" not in calls.read_text() and "logs=false" in calls.read_text()
    )  # never wrangler's own logs


def test_offline_writes_wait_in_the_queue(tmp_path, fake_db, monkeypatch):
    db, _ = fake_db
    w = _taste_work(tmp_path)
    monkeypatch.setenv("FAKE_OFFLINE", "1")
    r = taste.sync(w)
    assert r["sent"] == 0 and r["error"].startswith("wrangler exited 1") and taste.pending() == r["queued"]
    monkeypatch.delenv("FAKE_OFFLINE")
    assert taste.flush() == {"sent": r["queued"], "error": None} and taste.pending() == 0
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM proposals").fetchone()[0] > 0


def test_private_terms_never_reach_the_dataset(tmp_path, fake_db, monkeypatch):
    db, _ = fake_db
    w = _taste_work(tmp_path)
    terms = tmp_path / "terms.txt"
    terms.write_text("zebracorn\n")
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    flag = {"id": "f1", "kind": "private term", "label": "private term 1", "masked": "ze•••• (9 chars)",
            "severity": "review", "t0": 1, "t1": 2, "box": [0, 0, 10, 10], "frame": "1.jpg", "samples": 1}  # fmt: skip
    write_json(w / "privacy" / "flags.json", {"version": 1, "screen_size": [1280, 720], "flags": [flag]})
    taste.sync(w)
    dump = "\n".join(str(r) for r in sqlite3.connect(db).execute("SELECT * FROM proposals"))
    assert "private list" in dump and "zebracorn" not in dump


def test_export_is_one_query_to_chat_jsonl(tmp_path, fake_db):
    w = _taste_work(tmp_path)
    owner_requests.add(w, {"text": "Shorter please", "item": "clip:hook", "video_t": 5})
    decisions.save(w, {"clips": {"hook": "keep"}})
    taste.sync(w)
    out, n = taste.export(tmp_path / "out.jsonl")
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert n == len(lines) == 2
    for rec in lines:
        assert [m["role"] for m in rec["messages"]] == ["system", "user", "assistant"]
    text = json.dumps(lines)
    assert "Shorter please" in text and "Verdict: keep" in text and "look" in text  # the transcript window
    assert_mode(out, 0o600)


def test_without_taste_db_nothing_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_CONFIG", str(tmp_path / "none.toml"))
    w = _taste_work(tmp_path)
    assert taste.sync(w)["queued"] == 0
    with pytest.raises(SystemExit, match="taste_db"):
        cli.main(["taste", "sync", str(w.path)])


@pytest.mark.parametrize("text", ['taste_db = "Bad Name"', "taste_db = 3", 'taste_wrangler = ""'])
def test_taste_settings_are_checked(tmp_path, monkeypatch, text):
    from studio import config

    cfg = tmp_path / "cfg.toml"
    cfg.write_text(text + "\n")
    monkeypatch.setenv("STUDIO_CONFIG", str(cfg))
    with pytest.raises(SystemExit, match="taste_"):
        config.user_settings()


def test_spoken_private_terms_are_redacted_and_masks_left_out(tmp_path, fake_db, monkeypatch):
    db, _ = fake_db
    terms = tmp_path / "terms.txt"
    terms.write_text("zebracorn\n")
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    w = _taste_work(tmp_path)
    write_json(
        w / "transcript" / "words.json",
        {"segments": [{"words": [{"start": 10.2, "end": 10.6, "word": " zebracorn"}, {"start": 11, "end": 11.3, "word": " again"}]}]},
    )  # fmt: skip
    flag = {"id": "f1", "kind": "private term", "label": "private term 1", "masked": "ze•••• (9 chars)",
            "severity": "review", "t0": 10, "t1": 11, "box": [0, 0, 10, 10], "frame": "1.jpg", "samples": 1}  # fmt: skip
    write_json(w / "privacy" / "flags.json", {"version": 1, "screen_size": [1280, 720], "flags": [flag]})
    taste.sync(w)
    dump = "\n".join(str(r) for r in sqlite3.connect(db).execute("SELECT * FROM proposals"))
    assert "zebracorn" not in dump and "ze••••" not in dump and "[private" in dump


def test_full_resync_recovers_a_database_missing_rows(tmp_path, fake_db):
    db, _ = fake_db
    w = _taste_work(tmp_path)
    taste.sync(w)
    db.unlink()  # a new or restored database: the local state thinks everything was sent
    owner_requests.add(w, {"text": "a new comment", "item": "clip:hook"})
    r = taste.sync(w)
    assert r["error"] and taste.pending() > 0  # the comment's proposal and video aren't there
    r = taste.sync(w, full=True)
    assert r["error"] is None and taste.pending() == 0
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM decisions").fetchone() == (1,)


def test_a_finished_comment_pruned_for_size_stays_and_a_cut_short_line_loses_nothing(tmp_path, fake_db):
    db, _ = fake_db
    w = _taste_work(tmp_path)
    r = owner_requests.add(w, {"text": "tighter", "item": "clip:hook"})
    owner_requests.mark_done(w, [r["id"]], "trimmed it")
    taste.sync(w)
    doc = json.loads((w / "review" / "requests.json").read_text())
    doc["requests"] = []  # pruned (not removed on purpose)
    (w / "review" / "requests.json").write_text(json.dumps(doc))
    with open(taste.home() / "queue.jsonl", "a") as fh:
        fh.write('{"op": "upsert", "tab')  # a crash mid-line
    owner_requests.add(w, {"text": "and louder", "item": "video"})
    taste.sync(w)
    con = sqlite3.connect(db)
    assert sorted(c for (c,) in con.execute("SELECT comment FROM decisions")) == ["and louder", "tighter"]
    assert con.execute("SELECT COUNT(*) FROM outcomes").fetchone() == (1,)


def test_cap_never_breaks_and_only_talks_to_cap(tmp_path):
    import http.client

    a = _take(tmp_path, "one.cap", "https://cap.so/s/abcdef123")
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "source.json", {**w.source, "origin": str(a)})

    def broken(url):
        raise http.client.IncompleteRead(b"")

    assert cap.fetch(w, broken)["takes"][0]["reason"].startswith("couldn't reach Cap")
    assert cap.offline(w)
    for bad in ("http://cap.so/s/abcdef", "https://evil.example/x", "file:///etc/passwd"):
        with pytest.raises(urllib.error.URLError):
            cap._get(bad)
    # A summary row right after another text row (no newline between them) is still found.
    flight = '2:{"metadata":{"summary":"$40"}}\n3f:T3,abc40:T5,hello'
    html = (
        '<video src="https://v.cap.so/ownerAAAA1/videoBBBB2/r.mp4"></video>'
        f"<script>self.__next_f.push([1,{json.dumps(flight)}])</script>"
    )
    assert cap.parse_share(html)["summary"] == "hello"


def test_caps_words_in_the_kit_are_redacted(tmp_path, monkeypatch):
    terms = tmp_path / "terms.txt"
    terms.write_text("made-up\n")
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    a = _take(tmp_path, "one.cap", "https://cap.so/s/abcdef123")
    w = _work(tmp_path, {"edit": _plan()})
    write_json(w / "source.json", {**w.source, "origin": str(a)})
    cap.fetch(w, lambda u: VTT if u.endswith(".vtt") else _share_page())
    assert "made-up" not in cap.description(w).lower()


def test_private_spans_are_masked_in_every_text_field(tmp_path, fake_db, monkeypatch):
    db, _ = fake_db
    terms = tmp_path / "terms.txt"
    terms.write_text("zebracorn\n")
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    plan = _plan(
        title="Zebracorn launch",
        cuts=[{"source_in": 10, "source_out": 14, "kind": "retake", "why": "zebracorn said twice"}],
        chapters=[{"title": "Meet zebracorn", "source_time": 0}],
    )
    w = _work(tmp_path, {"edit": plan})
    write_json(
        w / "review" / "notes.json",
        {"flags": [{"title": "zebracorn tab", "what": "zebracorn's inbox", "why": "mail to a@example.com",
                    "regions": [{"t0": 1, "t1": 2, "x": 0, "y": 0, "w": 40, "h": 40}]}]},
    )  # fmt: skip
    r = owner_requests.add(w, {"text": "Hide the zebracorn tab please", "item": "video"})
    owner_requests.mark_done(w, [r["id"]], "Blurred zebracorn")
    taste.sync(w)
    con = sqlite3.connect(db)
    dump = "\n".join(
        str(row)
        for t in ("videos", "proposals", "decisions", "outcomes")
        for row in con.execute(f"SELECT * FROM {t}")
    )
    assert "zebracorn" not in dump.lower() and "a@example.com" not in dump
    assert "Hide the [private term 1] tab please" in dump  # only the span goes
    assert "[email]" in dump and con.execute("SELECT name FROM videos").fetchone() == (
        "[private term 1] launch",
    )
    # A folder named after the recording: its name is masked in every id too.
    named = Work(w.path.rename(w.path.with_name("zebracorn-demo")))
    taste.sync(named)
    ids = [i for t in ("videos", "proposals", "decisions") for (i, v) in con.execute(
        f"SELECT id, {'id' if t == 'videos' else 'video_id'} FROM {t}") for i in (i, v)]  # fmt: skip
    assert not any("zebracorn" in str(i).lower() for i in ids) and taste.video_id(named) in ids
    assert not list((taste.home() / "state").glob("*zebracorn*"))


def test_full_resync_of_one_video_keeps_the_others_queue(tmp_path, fake_db, monkeypatch):
    db, _ = fake_db
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _taste_work(tmp_path / "a")
    b = _taste_work(tmp_path / "b")
    b = Work(b.path.rename(b.path.with_name("other-video")))  # another video, another id
    taste.sync(a)
    gone = owner_requests.add(a, {"text": "taken back", "item": "video"})
    taste.sync(a)
    monkeypatch.setenv("FAKE_OFFLINE", "1")
    owner_requests.add(a, {"text": "waiting comment", "item": "video"})
    owner_requests.remove(a, [gone["id"]])
    taste.sync(a)
    waiting = taste.pending()
    assert waiting > 0
    with open(taste.home() / "queue.jsonl", "a") as fh:
        fh.write('{"op": "nonsense"}\n')  # not an op: skipped, never a crash
    r = taste.sync(b, full=True)
    assert taste.pending() >= waiting + r["queued"]  # A's rows and its delete are still queued
    monkeypatch.delenv("FAKE_OFFLINE")
    assert taste.flush()["error"] is None and taste.pending() == 0
    comments = [
        c for (c,) in sqlite3.connect(db).execute("SELECT comment FROM decisions WHERE source='comment'")
    ]
    assert comments == ["waiting comment"]


def test_an_automatic_flush_waits_after_a_failure(tmp_path, fake_db, monkeypatch, capsys):
    _, calls = fake_db
    w = _taste_work(tmp_path)
    monkeypatch.setenv("FAKE_OFFLINE", "1")
    assert taste.sync(w)["error"]
    n = len(calls.read_text().splitlines())
    owner_requests.add(w, {"text": "another", "item": "video"})
    r = taste.sync(w, patient=True)
    assert (
        r["error"].startswith("waiting after the last failure") and len(calls.read_text().splitlines()) == n
    )
    cli.main(["taste", "status"])
    assert "last failure: wrangler exited 1" in capsys.readouterr().out
    monkeypatch.delenv("FAKE_OFFLINE")
    assert taste.flush()["error"] is None and taste.last_error() is None
    assert not list(taste.home().glob("wrangler-logs*"))  # wrangler's log folder is removed after each call


def test_a_half_written_or_odd_meta_file_is_never_shared(tmp_path):
    d = tmp_path / "one.cap"
    d.mkdir()
    for text in ("{", "[]", '{"sharing": "yes"}', '{"sharing": {"link": 3}}'):
        (d / "recording-meta.json").write_text(text)
        assert cap.share_link(d) is None
    (d / "recording-meta.json").write_text('{"sharing": {"link": "https://cap.so/s/abcdef123\\n"}}')
    assert cap.share_link(d) == "https://cap.so/s/abcdef123"


def test_vtt_times_without_hours_or_with_short_fractions():
    vtt = "WEBVTT\n\n01:02.5 --> 01:04.25\nshort form\n\n00:00:01.000 --> 00:00:02,000\nlong form\n"
    assert cap.parse_vtt(vtt) == [
        {"t0": 62.5, "t1": 64.25, "text": "short form"},
        {"t0": 1.0, "t1": 2.0, "text": "long form"},
    ]


def test_overlapping_terms_are_masked_whole():
    import re as re_

    from studio import privacy_rules

    rules = privacy_rules.Rules(
        [(re_.compile("zebra", re_.I), "review", 1), (re_.compile("zebracorn", re_.I), "review", 2)]
    )
    old = privacy_rules.Rules.load
    privacy_rules.Rules.load = classmethod(lambda cls, path: rules)
    try:
        scrub = taste.scrubber()
    finally:
        privacy_rules.Rules.load = old
    assert scrub("a zebracorn call") == "a [private term 2] call"
    assert scrub("zebra and zebracorn") == "[private term 1] and [private term 2]"


def test_rows_under_an_older_video_id_move_to_the_new_one(tmp_path, fake_db, monkeypatch):
    db, _ = fake_db
    w = _taste_work(tmp_path)
    owner_requests.add(w, {"text": "tighter", "item": "clip:hook"})
    decisions.save(w, {"clips": {"hook": "keep"}})
    real = taste.video_id
    monkeypatch.setattr(taste, "video_id", lambda w: w.path.name)  # how older versions named it
    taste.sync(w)
    state = next((taste.home() / "state").glob("*.json"))
    doc = json.loads(state.read_text())
    doc.pop("_video_id")
    state.write_text(json.dumps(doc))
    monkeypatch.setattr(taste, "video_id", real)
    r = taste.sync(w)
    assert r["error"] is None
    con = sqlite3.connect(db)
    assert [v for (v,) in con.execute("SELECT id FROM videos")] == [taste.video_id(w)]
    for t in ("proposals", "decisions"):
        assert {v for (v,) in con.execute(f"SELECT DISTINCT video_id FROM {t}")} == {taste.video_id(w)}
