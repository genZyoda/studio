from studio.steps.mascot import plan_chunks
from studio.steps.render import bubble_geometry
from studio.subtitles import cues, to_srt
from studio.timeline import Tighten, Word, build_timeline


def test_chunks_are_short_contiguous_and_cover_the_parts():
    program = [
        {"type": "source", "name": "hook", "ranges": [[100, 105]]},
        {"type": "card", "name": "t", "duration": 2},
        {"type": "source", "name": "body", "ranges": [[0, 50]]},
    ]
    tl = build_timeline(program, 200.0, [], None, Tighten(silence=False))
    chunks = plan_chunks(tl, 20, None)
    assert [round(c["dur"], 3) for c in chunks] == [5, 20, 20, 10]
    assert chunks[1]["prog_start"] == 7.0  # after the card
    assert abs(sum(c["dur"] for c in chunks) - 55) < 1e-6
    only_body = plan_chunks(tl, 20, {"body"})
    assert all(c["prog_start"] >= 7 for c in only_body)


def test_bubble_matches_cap_bottom_right():
    x, y, side, r = bubble_geometry({"x": "right", "y": "bottom", "size": 30, "rounding": 100}, 1920, 1080)
    assert 340 < side < 400 and x + side < 1920 and y + side < 1080 and r > 0


def test_cues_and_srt():
    ws = [Word(i * 0.4, i * 0.4 + 0.3, f"w{i}") for i in range(30)]
    cs = cues(ws)
    assert all(len(c.text) <= 42 for c in cs)
    srt = to_srt(cs)
    assert srt.startswith("1\n00:00:00,000 --> ")
