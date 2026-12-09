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
