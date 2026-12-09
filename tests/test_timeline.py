from studio.timeline import (
    QUANTUM,
    Tighten,
    Word,
    build_timeline,
    fill_gaps,
    intersect,
    map_range,
    normalize,
    program_words,
    subtract,
    to_program,
    to_source,
    union,
)


def test_interval_math():
    assert normalize([[3, 4], [1, 2], [1.5, 2.5]]) == [(1, 2.5), (3, 4)]
    assert union([[0, 1]], [[1, 2]]) == [(0, 2)]
    assert intersect([[0, 10]], [[2, 3], [5, 6]]) == [(2, 3), (5, 6)]
    assert subtract([[0, 10]], [[2, 3], [5, 6]]) == [(0, 2), (3, 5), (6, 10)]
    assert fill_gaps([[0, 1], [1.2, 2]], 0.3) == [(0, 2)]
    assert fill_gaps([[0, 1], [1.2, 2]], 0.3, protect=[[1.05, 1.1]]) == [(0, 1), (1.2, 2)]


def _on_grid(t):
    return abs(t / QUANTUM - round(t / QUANTUM)) < 1e-4


def test_build_keeps_words_and_drops_silence_and_fillers():
    words = [Word(1.0, 1.4, "hello"), Word(1.5, 1.9, "there"), Word(4.0, 4.3, "um"), Word(4.4, 4.9, "okay")]
    speech = [[0.9, 2.0], [3.9, 5.0]]
    tl = build_timeline(
        [{"type": "source", "name": "a", "ranges": [[0, 10]]}], 10.0, words, speech, Tighten()
    )
    segs = tl["items"][0]["segments"]
    assert len(segs) == 2
    for s in segs:
        assert _on_grid(s["src_start"]) and _on_grid(s["src_end"]) and _on_grid(s["prog_start"])
    # every real word is fully kept
    for w in (words[0], words[1], words[3]):
        assert any(s["src_start"] <= w.start and w.end <= s["src_end"] for s in segs), w
    # the filler's middle is gone
    assert not any(s["src_start"] <= 4.15 < s["src_end"] for s in segs)
    assert abs(tl["duration"] - sum(s["src_end"] - s["src_start"] for s in segs)) < 1e-6


def test_cards_hook_and_mapping():
    program = [
        {"type": "source", "name": "hook", "ranges": [[50, 52]]},
        {"type": "card", "name": "title", "duration": 2, "text": "Hi"},
        {"type": "source", "name": "body", "ranges": [[0, 60]], "exclude": [[10, 20]]},
    ]
    tl = build_timeline(program, 60.0, [], None, Tighten(silence=False))
    assert [i["type"] for i in tl["items"]] == ["source", "card", "source"]
    assert abs(tl["duration"] - (2 + 2 + 50)) < 1e-6
    assert to_program(tl, 51.0, part="hook") == 1.0
    assert abs(to_program(tl, 51.0, part="body") - (4 + 41)) < 1e-6
    assert abs(to_program(tl, 15.0, part="body") - (4 + 10)) < 1e-6  # cut moment snaps forward
    assert abs(to_source(tl, 4.5) - 0.5) < 1e-6
    assert map_range(tl, 5, 25, part="body") == [(9.0, 19.0)]


def test_program_words_follow_the_cut():
    program = [{"type": "source", "name": "a", "ranges": [[0, 2], [5, 7]]}]
    tl = build_timeline(program, 10.0, [], None, Tighten(silence=False))
    words = [Word(0.5, 0.8, "one"), Word(3.0, 3.3, "gone"), Word(5.5, 5.8, "two")]
    out = program_words(tl, words)
    assert [w.text for w in out] == ["one", "two"]
    assert abs(out[1].start - 2.5) < 1e-6
