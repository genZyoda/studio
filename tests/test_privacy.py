from studio.privacy import blur_boxes, build_flags, decide
from studio.privacy_rules import AUTO, REVIEW, Rules, mask

from .conftest import FAKE_EMAIL, FAKE_KEY

R = Rules([])


def kinds(line):
    return {(h.kind, h.severity) for h in R.classify(line)}


def test_obvious_things_are_auto():
    assert ("secret", AUTO) in kinds(f"export KEY={FAKE_KEY}")
    assert ("email", AUTO) in kinds(f"from {FAKE_EMAIL}")
    assert ("id", AUTO) in kinds("account 123e4567-e89b-12d3-a456-426614174000")
    assert ("id", AUTO) in kinds("db " + "0f" * 16)
    assert ("secret", AUTO) in kinds("https://example.com/cb?token=abcdef123456")
    assert ("card", AUTO) in kinds("card 4111 1111 1111 1111")
    assert ("phone", AUTO) in kinds("call (415) 555-2671")


def test_uncertain_things_are_review():
    assert ("address", REVIEW) in kinds("123 Market Street")
    assert ("url", REVIEW) in kinds("open my-app.example.workers.dev now")
    assert ("sensitive", REVIEW) in kinds("Billing: payment failed")


def test_ordinary_text_is_clean():
    for line in [
        "Weekly review of the queue",
        "Install the example app from GitHub",
        "Approve",
        "README.md",
        "github.com/someone/project",
        "2026-12-08 15:05",
        "Version 1.2.3",
    ]:
        assert R.classify(line) == [], line


def test_private_terms_file(tmp_path):
    f = tmp_path / "terms.txt"
    f.write_text("# comment\nsecretcity\n!codename\n")
    r = Rules.load(f)
    assert {(h.kind, h.severity) for h in r.classify("I live in SecretCity")} == {("private term", REVIEW)}
    assert {(h.kind, h.severity) for h in r.classify("codename zeta")} == {("private term", AUTO)}


def test_mask_never_reveals_the_value():
    m = mask(FAKE_KEY)
    assert FAKE_KEY not in m and FAKE_KEY[5:15] not in m


def _hit(kind, sev, box):
    return {"kind": kind, "severity": sev, "label": kind, "masked": "", "box": box}


def test_flags_merge_across_frames_and_split_on_move():
    frames = [
        {"file": "1.jpg", "t": 1.0, "until": 1.5, "hits": [_hit("email", AUTO, [10, 10, 200, 30])]},
        {"file": "2.jpg", "t": 1.5, "until": 4.0, "hits": [_hit("email", AUTO, [10, 11, 201, 31])]},
        {"file": "3.jpg", "t": 4.0, "until": 6.0, "hits": [_hit("email", AUTO, [10, 300, 200, 320])]},
    ]
    flags = build_flags(frames, 10.0)
    assert len(flags) == 2
    assert flags[0]["t0"] == 0.5 and flags[0]["t1"] == 4.5
    assert flags[1]["t0"] == 3.5


def test_decide_and_boxes():
    flags = [
        {"id": "a", "severity": AUTO, "box": [10, 10, 100, 30], "t0": 1, "t1": 2},
        {"id": "b", "severity": REVIEW, "box": [10, 10, 100, 30], "t0": 3, "t1": 4},
        {"id": "c", "severity": REVIEW, "box": [500, 500, 600, 520], "t0": 3, "t1": 4},
    ]
    assert [f["id"] for f in decide(flags, {"flags": {}})] == ["a", "b", "c"]
    assert [f["id"] for f in decide(flags, {"flags": {}}, pending="keep")] == ["a"]
    assert [f["id"] for f in decide(flags, {"flags": {"a": "keep", "c": "keep"}})] == ["b"]
    boxes = blur_boxes(decide(flags, {"flags": {}}), [], (1280, 720))
    assert len(boxes) == 2  # a and b share a box: one filter with two time spans
    same = next(b for b in boxes if len(b["spans"]) == 2)
    assert same["spans"] == [[1, 2], [3, 4]]
    for b in boxes:
        assert b["x"] >= 2 and b["y"] >= 2 and b["x"] + b["w"] <= 1278 and b["y"] + b["h"] <= 718


def test_two_same_kind_hits_on_one_line_stay_two_flags_across_frames():
    from studio.privacy import build_flags

    hit = {"kind": "email", "severity": "auto", "label": "email", "masked": "a***", "box": [0, 0, 100, 20]}
    frames = [
        {"t": float(i), "until": float(i + 1), "file": f"{i:06d}.jpg", "hits": [dict(hit), dict(hit)]}
        for i in range(5)
    ]
    assert len(build_flags(frames, 5.0)) == 2


def test_frame_times_pair_by_frame_number():
    from studio.steps.privacy import frame_times

    log = (
        "[Parsed_showinfo_3 @ 0x1] n:   0 pts:      0 pts_time:0       duration: 1\n"
        "[Parsed_showinfo_3 @ 0x1] n:   1 pts:      3 pts_time:1.5     duration: 1\n"
        "[Parsed_showinfo_3 @ 0x1] n: 842 pts:   2986 pts_time:1493    duration: 1\n"
    )
    assert frame_times(log) == {0: 0.0, 1: 1.5, 842: 1493.0}


def test_red_style_boxes_stay_apart_and_render_a_red_fill():
    from studio.privacy import blur_boxes
    from studio.steps.render import _delogo_chain

    plain = {"t0": 1.0, "t1": 2.0, "x": 100, "y": 100, "w": 200, "h": 300}
    red = plain | {"style": "red"}
    boxes = blur_boxes([], [plain, red], (1528, 858))
    assert sorted(b.get("style", "") for b in boxes) == ["", "red"]
    chain = _delogo_chain(boxes, 0.0, 10.0)
    assert sum(c.startswith("delogo=") for c in chain) == 2
    assert [c for c in chain if c.startswith("drawbox=")] and all(
        "0xd6283a" in c for c in chain if "drawbox" in c
    )
