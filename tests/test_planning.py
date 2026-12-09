"""The planner flow on synthetic data: the request, the check, cuts in the timeline, comparing
plans, the camera bubble when there is no mascot, and the CLI around them."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from studio import cli, config, planning
from studio.steps.timeline_step import program_with_cuts
from studio.timeline import Tighten, Word, build_timeline
from studio.workdir import Work, read_json, write_json

from .conftest import FAKE_EMAIL, FAKE_KEY, fake_words

FF = config.tools().ffmpeg if shutil.which("ffmpeg") else ""


def _words(spec: list[tuple[float, str]]) -> list[Word]:
    out = []
    for t, text in spec:
        for i, wd in enumerate(text.split()):
            out.append(Word(t + i * 0.5, t + i * 0.5 + 0.4, wd))
    return out


WORDS = _words(
    [
        (1.0, "so um let me start"),  # a false start
        (6.0, "Hello everyone. This is the queue."),
        (14.0, "It runs every night and files a report."),
        (30.0, "Thanks for watching."),
    ]
)
DUR = 40.0


def _plan(**extra) -> dict:
    plan = {
        "version": 1,
        "title": "Synthetic",
        "program": [{"type": "source", "name": "main", "ranges": [[0, DUR]]}],
        "cuts": [{"source_in": 0.5, "source_out": 5.5, "kind": "false-start", "why": "restarts at 6 s"}],
        "clips": [
            {
                "name": "queue",
                "source_in": 6.0,
                "source_out": 22.0,
                "hook": "Hello everyone.",
                "why": "names the thing",
                "post": "a post",
            }
        ],
        "chapters": [{"title": "Intro", "source_time": 6.0}, {"title": "End", "source_time": 30.0}],
        "thumbnails": [{"source_time": 15.0, "text": "Queue", "why": "the queue on screen"}],
        "mascot": "none",
    }
    plan.update(extra)
    return plan


# ----------------------------------------------------------------------------- request


def test_lines_break_at_pauses_and_pauses_are_listed():
    lines = planning.lines(WORDS)
    assert [ln["text"] for ln in lines][0] == "so um let me start"
    assert lines[1]["t0"] == 6.0 and lines[1]["text"].startswith("Hello everyone.")
    gaps = planning.pauses(WORDS, DUR)
    assert gaps[0] == pytest.approx((3.4, 6.0))  # the 1 s before the first word is too short to list
    assert any(a < 25 < b for a, b in gaps)  # the long gap before "Thanks"
    assert gaps[-1][1] == DUR


def test_frames_follow_screen_changes_and_cover_the_whole_recording():
    frames = [{"t": t} for t in (0.0, 0.5, 0.6, 2.0, 50.0, 51.0)]
    changes = planning.screen_changes(frames)
    assert changes == [0.0, 2.0, 50.0, 51.0]  # 0.5 and 0.6 are within a second of 0.0
    picked = planning.pick_frames(changes, 600.0, most=8, every=60.0)
    assert len(picked) <= 8
    assert max(b - a for a, b in zip([0.0, *picked], [*picked, 600.0], strict=True)) <= 600 / 8 * 2
    few = planning.pick_frames([5.0], 100.0, most=10, every=60.0)
    assert few == [0.0, 5.0, 60.0]


def test_request_has_the_transcript_pauses_frames_and_schema():
    frames = [
        {"t": 1.0, "file": "/w/look/frames/000.jpg", "text": "Tab one\nQueue page"},
        {"t": 9.0, "file": "/w/look/frames/001.jpg", "text": "Tab one\nQueue page"},
        {"t": 20.0, "file": "/w/look/frames/002.jpg", "text": "Tab one\nReport ready"},
    ]
    md = planning.request_markdown(
        title="t",
        duration=DUR,
        has_camera=True,
        mascots=["m1"],
        text_lines=planning.lines(WORDS),
        gaps=planning.pauses(WORDS, DUR),
        changes=[1.0, 9.0, 20.0],
        frames=frames,
        draft_path="/w/plan/draft.json",
        check_cmd="studio plan /w --check",
    )
    assert "[6.00–" in md and "(pause" in md
    assert "/w/plan/draft.json" in md and "studio plan /w --check" in md
    assert "`m1`" in md
    assert "(same text as before)" in md  # frame 2 repeats frame 1
    assert "Report ready" in md and md.count("Tab one") == 1  # only new lines are repeated
    schema = md.split("```json", 1)[1].split("```", 1)[0]
    assert json.loads(schema)["title"].startswith("studio plan")


def test_look_redacts_private_lines(tmp_path, monkeypatch):
    from studio.privacy_rules import Rules
    from studio.steps.look import redact

    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(tmp_path / "none.txt"))
    out = redact(
        ["Weekly review", f"api_key={FAKE_KEY}", f"mail {FAKE_EMAIL}"], Rules.load(tmp_path / "none.txt")
    )
    assert out[0] == "Weekly review"
    assert all(o.startswith("[private:") for o in out[1:])
    assert FAKE_KEY not in " ".join(out) and FAKE_EMAIL not in " ".join(out)


# ----------------------------------------------------------------------------- check


def test_a_good_plan_passes_and_its_edges_snap_to_words():
    draft = _plan(cuts=[{"source_in": 0.7, "source_out": 6.1, "kind": "false-start", "why": "restart"}])
    plan, errors, notes = planning.check_plan(draft, DUR, WORDS, ["m1"])
    assert errors == []
    cut = plan["cuts"][0]
    # 0.7 is before any word; 6.1 is early in "Hello" (6.0-6.4): the cut ends at the word's start.
    assert cut["source_in"] == 0.7 and cut["source_out"] == 6.0
    assert any("word edges" in n for n in notes)
    assert plan["mascot"] == "none"


def test_snapping_never_clips_a_kept_word():
    assert planning.snap_keep(6.2, 14.1, WORDS) == (6.0, 14.4)
    # A cut ending late in a word takes the whole word; starting late in one keeps it.
    assert planning.snap_cut(6.3, 14.35, WORDS) == (6.4, 14.4)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"version": 2}, "version"),
        ({"program": []}, "program"),
        ({"program": [{"type": "source", "name": "a", "ranges": [[10, 5]]}]}, "not inside the recording"),
        ({"program": [{"type": "source", "name": "a", "ranges": [[0, 99]]}]}, "not inside the recording"),
        ({"cuts": [{"source_in": 1, "source_out": 2, "kind": "whim", "why": "x"}]}, "kind"),
        ({"cuts": [{"source_in": 1, "source_out": 2, "kind": "retake"}]}, "say why"),
        ({"clips": [{"name": "c", "source_in": 1.0, "source_out": 3.0}]}, "clips are"),
        ({"clips": [{"name": "c", "source_in": 0.5, "source_out": 7.0}]}, "in the cut"),
        ({"clips": [{"name": "c", "source_in": 6, "source_out": 20, "part": "nope"}]}, "not in the program"),
        ({"chapters": [{"title": "x", "source_time": 1.0}]}, "not in the kept seconds"),
        ({"thumbnails": [{"source_time": 2.0}]}, "not in the kept seconds"),
        ({"mascot": {"name": "ghost"}}, "not installed"),
        ({"mascot": {"name": "m1", "parts": ["nope"]}}, "not in the program"),
        ({"mascot": "maybe"}, "mascot"),
    ],
)
def test_bad_plans_say_what_is_wrong(change, message):
    _plan_, errors, _ = planning.check_plan(_plan(**change), DUR, WORDS, ["m1"])
    assert any(message in e for e in errors), errors


def test_a_range_a_little_past_the_end_is_clamped():
    plan, errors, _ = planning.check_plan(
        _plan(program=[{"type": "source", "name": "main", "ranges": [[0, DUR + 0.3]]}]), DUR, WORDS
    )
    assert errors == [] and plan["program"][0]["ranges"] == [[0.0, DUR]]


def test_a_chapter_just_inside_a_cut_moves_to_the_next_kept_second():
    plan, errors, notes = planning.check_plan(
        _plan(chapters=[{"title": "x", "source_time": 4.5}]), DUR, WORDS
    )
    assert errors == [] and plan["chapters"][0]["source_time"] == 5.5
    assert any("moved to 5.50" in n for n in notes)


def test_missing_hooks_are_notes_not_errors():
    clip = {"name": "c", "source_in": 6.0, "source_out": 22.0}
    _p, errors, notes = planning.check_plan(_plan(clips=[clip]), DUR, WORDS)
    assert errors == [] and {"clips[0]: no hook", "clips[0]: no why", "clips[0]: no post"} <= set(notes)


def test_cuts_come_out_of_every_source_part_in_the_timeline():
    plan = _plan(
        program=[
            {"type": "source", "name": "hook", "ranges": [[14, 18]]},
            {"type": "source", "name": "main", "ranges": [[0, DUR]]},
        ],
        cuts=[
            {"source_in": 0.5, "source_out": 5.5, "kind": "false-start", "why": "x"},
            {"source_in": 16, "source_out": 17, "kind": "repeat", "why": "y"},
        ],  # fmt: skip
    )
    prog = program_with_cuts(plan)
    assert prog[0]["exclude"] == [[0.5, 5.5], [16, 17]]
    tl = build_timeline(prog, DUR, WORDS, None, Tighten(silence=False, fillers=False))
    for item in tl["items"]:
        for s in item["segments"]:
            assert s["src_end"] <= 0.6 or s["src_start"] >= 5.4
            assert s["src_end"] <= 16.1 or s["src_start"] >= 16.9
    card = {"type": "card", "name": "c", "duration": 1, "text": "x"}
    assert program_with_cuts({"program": [card], "cuts": plan["cuts"]}) == [card]


def test_compare_counts_what_each_plan_keeps():
    a = _plan()
    b = _plan(cuts=[{"source_in": 25, "source_out": 40, "kind": "dead-air", "why": "x"}], clips=[])
    c = planning.compare(a, b, DUR, WORDS)
    assert c["kept_a"] == pytest.approx(35.0) and c["kept_b"] == pytest.approx(25.0)
    assert c["kept_both"] == pytest.approx(20.0)
    assert c["only_a"] == [(25.0, 40.0)]
    assert c["only_b"] == [(0.5, 5.5)]
    assert c["words_a"] - c["words_both"] == 3  # "Thanks for watching."
    assert c["clips"] == [{"a": "queue", "b": None, "overlap": 0.0}]
    text = planning.compare_text(c, "auto", "hand")
    assert "Kept only by auto" in text and "queue ~ (no match)" in text
    back = planning.compare(b, a, DUR, WORDS)
    assert back["clips_b_unmatched"] == ["queue"]
    assert "(no match) ~ queue" in planning.compare_text(back, "hand", "auto")
    assert "+ 1 shorter stretches" in planning.compare_text(c, "a", "b", min_s=6.0)


# ----------------------------------------------------------------------------- CLI


def _work(tmp_path: Path, camera: Path | None = None) -> Work:
    w = Work(tmp_path / "w")
    write_json(
        w / "source.json",
        {
            "screen": str(tmp_path / "screen.mp4"),
            "screen_size": [640, 360],
            "camera": str(camera) if camera else None,
            "camera_size": [320, 240] if camera else None,
            "duration": 12.0,
            "camera_layout": {"x": "right", "y": "bottom", "size": 30.0, "rounding": 100.0},
        },
    )
    fake_words(w / "transcript" / "words.json")
    return w


def test_plan_check_installs_a_passing_plan_and_keeps_the_last_one(tmp_path, studio_root, capsys):
    w = _work(tmp_path)
    draft = {
        "version": 1,
        "title": "t",
        "program": [{"type": "source", "name": "main", "ranges": [[0, 12]]}],
        "cuts": [{"source_in": 4.9, "source_out": 8.0, "kind": "tangent", "why": "off topic"}],
        "mascot": "none",
    }
    write_json(w / "plan" / "draft.json", draft)
    write_json(w / "plan" / "edit.json", {"version": 1, "title": "old", "program": draft["program"]})
    cli.main(["plan", str(w.path), "--check"])
    out = capsys.readouterr().out
    assert "plan OK" in out and "studio make" in out
    assert read_json(w / "plan" / "edit.json")["cuts"][0]["kind"] == "tangent"
    assert read_json(w / "plan" / "edit.prev.json")["title"] == "old"

    write_json(w / "plan" / "bad.json", {**draft, "cuts": [{"source_in": 1, "source_out": 2}]})
    with pytest.raises(SystemExit) as e:
        cli.main(["plan", str(w.path), "--check", "plan/bad.json", "--out", "plan/auto.json"])
    assert "problem" in str(e.value)
    assert not (w / "plan" / "auto.json").exists()

    cli.main(["plan", str(w.path), "--compare", "plan/edit.json", "plan/edit.prev.json"])
    assert "Kept only by edit.prev" in capsys.readouterr().out


def test_planner_api_is_a_priced_stub_that_spends_nothing(tmp_path, studio_root, capsys):
    w = _work(tmp_path)
    with pytest.raises(SystemExit) as e:
        cli.main(["plan", str(w.path), "--planner", "api"])
    assert "not built" in str(e.value)
    out = capsys.readouterr().out
    assert "Claude Sonnet 5.5" in out and "$0 extra" in out


def test_no_mascot_writes_none_and_refuses_a_mascot_too(tmp_path, studio_root):
    w = _work(tmp_path)
    cli._ensure_plan(w, None, None, None, no_mascot=True)
    assert read_json(w / "plan" / "edit.json")["mascot"] == "none"
    with pytest.raises(SystemExit):
        cli._ensure_plan(w, None, "m1", None, no_mascot=True)
    # Naming a mascot later replaces "none".
    cli._ensure_plan(w, None, "m1", None)
    assert read_json(w / "plan" / "edit.json")["mascot"] == {"name": "m1"}


# ----------------------------------------------------------------------------- the camera bubble


def test_the_bubble_is_the_mascot_else_the_camera(tmp_path, monkeypatch):
    from studio.steps import render

    cam = tmp_path / "cam.mp4"
    cam.write_bytes(b"x")
    w = _work(tmp_path, cam)
    monkeypatch.delenv("STUDIO_MASCOT", raising=False)
    write_json(w / "plan" / "edit.json", {"mascot": "none"})
    assert render.bubble(w) == "camera"
    write_json(w / "plan" / "edit.json", {"mascot": {"name": None}})
    assert render.bubble(w) == "camera"
    write_json(w / "plan" / "edit.json", {"mascot": "none", "camera": False})
    assert render.bubble(w) is None
    src = read_json(w / "source.json")
    write_json(w / "source.json", {**src, "camera_layout": {**src["camera_layout"], "hidden": True}})
    write_json(w / "plan" / "edit.json", {"mascot": "none"})
    assert render.bubble(w) is None
    monkeypatch.setenv("STUDIO_MASCOT", "m1")  # "none" in the plan wins over the environment
    from studio.steps.mascot import mascot_name

    assert mascot_name(w) is None


@pytest.mark.skipif(sys.platform != "darwin" or not FF, reason="render decodes with VideoToolbox")
def test_the_camera_is_cut_on_the_same_frames_as_the_screen(tmp_path):
    from studio.steps.render import build_graph

    for name, src in (
        ("screen.mp4", "testsrc2=s=320x200:r=30:d=12"),
        ("cam.mp4", "testsrc=s=320x240:r=30:d=12"),
    ):
        subprocess.run([FF, "-v", "error", "-y", "-f", "lavfi", "-i", src, "-pix_fmt", "yuv420p", str(tmp_path / name)],
                       check=True)  # fmt: skip
    w = _work(tmp_path, tmp_path / "cam.mp4")
    program = [
        {"type": "source", "name": "a", "ranges": [[1, 3]]},
        {"type": "card", "name": "t", "duration": 1.0, "text": "Title"},
        {"type": "source", "name": "b", "ranges": [[5, 9]]},
    ]
    tl = build_timeline(program, 12.0, [], None, Tighten(silence=False))
    (tmp_path / "cards").mkdir()
    st = {"width": 640, "height": 360, "camera": True}
    inputs, graph, n = build_graph(w, tl, st, [], tmp_path / "cards")
    assert n == 4 and graph.count("concat=") == 2
    out = tmp_path / "cam-out.mp4"
    subprocess.run([FF, "-v", "error", "-y", *inputs, "-filter_complex", graph + ";[base]nullsink", "-map", "[cam]", "-c:v", "libx264",
                    str(out)], check=True)  # fmt: skip
    probe = shutil.which("ffprobe") or str(Path(FF).with_name("ffprobe"))
    n_frames = subprocess.run(
        [probe, "-v", "error", "-count_frames", "-show_entries", "stream=nb_read_frames,width,height", "-of", "csv=p=0",
         str(out)], capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    width, height, frames = n_frames.split(",")
    assert width == height and int(frames) == (2 + 1 + 4) * 30


# ----------------------------------------------------------------------------- estimate


def test_the_estimate_prices_the_api_planner_and_uses_measured_lipsync():
    from studio import estimate as E

    assert E.MAC_LIPSYNC_S_PER_MIN.basis == "measured"
    tin, tout = E.planner_tokens(25)
    assert 30_000 < tin < 80_000 and tout == 20_000
    opus, sonnet = E.planner_api(25, "Claude Opus 5.5"), E.planner_api(25, "Claude Sonnet 5.5")
    assert 0 < sonnet < opus < 2.0
    assert E.planner_api(25, "Claude Opus 5.5", request_chars=4000, frames=0) < opus
    assert "$0 extra" in E.planner_text(25)
    assert config  # imported for the studio_root fixture's environment


# ----------------------------------------------------------------------------- review fixes


def test_look_frames_are_painted_over_where_the_scan_flagged_something():
    from studio.steps.look import frame_filter, masks_at

    boxes = [
        {"x": 10, "y": 20, "w": 30, "h": 40, "spans": [[5.0, 8.0]]},
        {"x": 1, "y": 1, "w": 4, "h": 4, "spans": [[50.0, 60.0]]},
    ]
    assert (
        masks_at(boxes, 7.0) == boxes[:1]
        and masks_at(boxes, 4.6) == boxes[:1]
        and masks_at(boxes, 20.0) == []
    )
    vf = frame_filter(masks_at(boxes, 6.0), [640, 360], 320)
    assert vf == "scale=640:360,drawbox=x=10:y=20:w=30:h=40:color=black:t=fill,scale=320:-2"


def test_the_look_step_reads_again_when_a_private_term_is_added(tmp_path, studio_root, monkeypatch):
    from studio.steps.look import _params

    w = _work(tmp_path)
    terms = tmp_path / "terms.txt"
    monkeypatch.setenv("STUDIO_PRIVATE_TERMS", str(terms))
    before = _params(w)
    terms.write_text("projectx\n")
    assert _params(w) != before


def test_check_keeps_the_owners_settings_the_draft_leaves_out(tmp_path, studio_root, capsys):
    w = _work(tmp_path)
    manual = [{"t0": 1, "t1": 2, "x": 0, "y": 0, "w": 50, "h": 20}]
    write_json(
        w / "plan" / "edit.json",
        {
            "version": 1,
            "title": "old",
            "program": [{"type": "source", "name": "main", "ranges": [[0, 12]]}],
            "privacy": {"manual": manual},
            "output": {"file": "mine.mp4"},
            "mascot": {"name": None, "mode": "liveportrait", "fps": 12},
        },
    )
    draft = {
        "version": 1,
        "title": "new",
        "program": [{"type": "source", "name": "main", "ranges": [[0, 12]]}],
        "mascot": {"name": None, "parts": ["main"]},
        "output": {"file": "agent.mp4"},
    }
    write_json(w / "plan" / "draft.json", draft)
    cli.main(["plan", str(w.path), "--check"])
    plan = read_json(w / "plan" / "edit.json")
    assert plan["privacy"]["manual"] == manual  # carried over
    assert plan["output"] == {"file": "agent.mp4"}  # the draft set it
    assert plan["mascot"] == {"name": None, "parts": ["main"], "mode": "liveportrait", "fps": 12}
    assert "kept privacy" in capsys.readouterr().out


@pytest.mark.parametrize(
    "change, message",
    [
        (
            {"clips": [{"name": "c", "source_in": 6, "source_out": 20, "part": ["main"]}]},
            "not in the program",
        ),
        ({"chapters": [{"title": "x", "card": ["t"]}]}, "not in the program"),
        ({"chapters": [{"title": "x", "source_time": 6.0, "part": ["main"]}]}, "not in the program"),
        ({"thumbnails": [{"source_time": 6.0, "part": 3}]}, "not in the program"),
        ({"mascot": {"name": "m1", "parts": 3}}, "list of part names"),
        ({"mascot": {"name": "m1", "mode": "puppet"}}, "mascot.mode"),
        ({"output": {"file": "../../escape.mp4"}}, "output.file"),
        ({"output": {"file": "/abs/video.mp4"}}, "output.file"),
        (
            {"program": [{"type": "card", "name": "t", "duration": 2, "text": "x", "background": "red;x"}]},
            "background",
        ),
    ],
)
def test_badly_typed_fields_are_errors_not_crashes(change, message):
    _p, errors, _ = planning.check_plan(_plan(**change), DUR, WORDS, ["m1"])
    assert any(message in e for e in errors), errors


def test_rechecking_an_installed_plan_moves_nothing():
    plan, errors, _ = planning.check_plan(_plan(), DUR, WORDS)
    again, errors2, notes = planning.check_plan(plan, DUR, WORDS)
    assert errors == errors2 == [] and not [n for n in notes if "word edges" in n]


def test_rewording_a_cut_does_not_change_the_timeline(tmp_path):
    from studio.steps.timeline_step import _params

    w = _work(tmp_path)
    write_json(w / "plan" / "edit.json", _plan())
    before = _params(w)
    reworded = _plan()
    reworded["cuts"][0]["why"] = "said better"
    write_json(w / "plan" / "edit.json", reworded)
    assert _params(w) == before


def test_compare_tolerates_an_unchecked_draft():
    draft = _plan(
        cuts=[{"source_in": 1}], program=[{"type": "source", "name": "m", "ranges": [[0, 10], "x"]}]
    )
    c = planning.compare(draft, _plan(), DUR, WORDS)
    assert c["kept_a"] == pytest.approx(10.0)
