from studio.steps import render


TL = {
    "duration": 30.0,
    "items": [
        {
            "type": "source",
            "name": "body",
            "segments": [{"src_start": 100.0, "src_end": 130.0, "prog_start": 0.0}],
        }
    ],
}


def test_overlay_spans_map_source_to_program():
    assert render.overlay_spans(TL, {"source_time": 110.0, "duration": 4}) == (10.0, 14.0)
    assert render.overlay_spans(TL, {"source_time": 128.0, "duration": 5}) == (28.0, 30.0)


def test_overlay_chain_builds_clip_and_text(tmp_path, monkeypatch):
    monkeypatch.setattr(render, "_mask", lambda w, side, radius, height=None: tmp_path / "mask.png")
    st = {
        "width": 1920,
        "height": 1080,
        "overlays": [
            {"source_time": 110.0, "duration": 4, "video": str(tmp_path / "a.mp4"), "crop": [1, 2, 3, 4]},
            {"source_time": 112.0, "duration": 2, "text": "hello :(", "position": "top"},
        ],
    }
    out, vlast, nxt = render.overlay_chain(tmp_path, TL, st, "vk", 5, (10, 20, 368, 80), ["-i"], tmp_path)
    assert nxt == 7 and vlast == "ov1t"
    assert out[0][0][1] == str(tmp_path / "a.mp4")
    assert "crop=3:4:1:2" in out[0][1] and "setpts=PTS-STARTPTS+10.0000/TB" in out[0][1]
    assert "drawtext" in out[1][1] and (tmp_path / "overlay1.txt").read_text() == "hello :("
