"""The owner's default presenter (camera, mascot or none), from their config file. Synthetic only."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from studio import cli, config, presenter
from studio.config import UserSettings
from studio.steps import render
from studio.steps.clips import (
    CAPTION_MARGIN,
    FACE_H,
    FACE_W,
    FACE_Y,
    SCREEN_H,
    SCREEN_Y,
    VH,
    VW,
    best_window,
    clip_focus,
    column_motion,
    crop_x,
    screen_band,
    sub_timeline,
)
from studio.timeline import Tighten, build_timeline
from studio.workdir import Work, read_json, write_json

from .conftest import FFMPEG, fake_words, has_h264

CAMERA = UserSettings(default_presenter="camera")


def _config(tmp_path: Path, monkeypatch, text: str | bytes) -> None:
    f = tmp_path / "config.toml"
    f.write_bytes(text if isinstance(text, bytes) else text.encode())
    monkeypatch.setenv("STUDIO_CONFIG", str(f))


# ----------------------------------------------------------------------------- the config file


def test_no_config_file_means_no_preference():
    assert config.user_settings() == UserSettings()


def test_the_config_file_sets_the_default_presenter(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, 'default_presenter = "camera"\n')
    assert config.user_settings() == CAMERA
    _config(tmp_path, monkeypatch, 'default_presenter = "mascot"\ndefault_mascot = "owl"\n')
    assert config.user_settings() == UserSettings("mascot", "owl")


@pytest.mark.parametrize(
    "text",
    [
        'default_presenter = "puppet"\n',
        'default_presenter = "mascot"\n',  # which mascot?
        'default_mascot = ""\n',
        "default_presenter = camera\n",  # not TOML
        b"\xff\xfe",  # not text
    ],
)
def test_a_broken_config_stops_with_the_reason(tmp_path, monkeypatch, text):
    _config(tmp_path, monkeypatch, text)
    with pytest.raises(SystemExit) as e:
        config.user_settings()
    assert "config.toml" in str(e.value)


# ----------------------------------------------------------------------------- the rule


def test_camera_fills_an_open_plan_and_never_overrides_a_named_mascot():
    for open_plan in ({}, {"mascot": None}, {"mascot": {"name": None}}):
        plan, notes = presenter.apply_default(open_plan, CAMERA)
        assert plan["mascot"] == "none" and notes
    named = {"mascot": {"name": "owl"}}
    plan, notes = presenter.apply_default(named, CAMERA)
    assert plan == named and "owl" in notes[0]
    assert presenter.apply_default({"mascot": "none"}, CAMERA) == ({"mascot": "none"}, [])


def test_mascot_and_none_defaults_and_no_preference():
    plan, _ = presenter.apply_default({"mascot": {"parts": ["body"]}}, UserSettings("mascot", "owl"))
    assert plan["mascot"] == {"parts": ["body"], "name": "owl"}
    plan, _ = presenter.apply_default({}, UserSettings("none"))
    assert plan == {"mascot": "none", "camera": False}
    plan, _ = presenter.apply_default({"camera": True}, UserSettings("none"))
    assert plan["camera"] is True  # the plan's own camera setting wins
    assert presenter.apply_default({}, UserSettings()) == ({}, [])


def test_the_request_tells_the_editor_the_default():
    assert '"mascot": "none"' in presenter.request_line(CAMERA, True, ["owl"])
    assert "no camera" in presenter.request_line(CAMERA, False, [])
    assert "`owl`" in presenter.request_line(UserSettings("mascot", "owl"), True, [])
    assert presenter.request_line(UserSettings(), True, ["owl"]) is None


# ----------------------------------------------------------------------------- the CLI


def _work(tmp_path: Path, camera: bool = True) -> Work:
    w = Work(tmp_path / "w")
    tmp_path.mkdir(parents=True, exist_ok=True)
    cam = tmp_path / "cam.mp4"
    if camera and not cam.exists():
        cam.write_bytes(b"x")
    write_json(
        w / "source.json",
        {
            "screen": str(tmp_path / "screen.mp4"),
            "screen_size": [640, 360],
            "camera": str(cam) if camera else None,
            "camera_size": [320, 240] if camera else None,
            "duration": 12.0,
            "camera_layout": {"x": "right", "y": "bottom", "size": 30.0, "rounding": 100.0},
        },
    )
    fake_words(w / "transcript" / "words.json")
    return w


def test_a_new_default_plan_uses_the_camera_without_writing_it(tmp_path, studio_root, monkeypatch):
    monkeypatch.delenv("STUDIO_MASCOT", raising=False)
    _config(tmp_path, monkeypatch, 'default_presenter = "camera"\n')
    w = _work(tmp_path)
    cli._ensure_plan(w, None, None, None)
    assert presenter.is_open(read_json(w / "plan" / "edit.json"))  # the file keeps it open
    assert w.plan["mascot"] == "none" and render.bubble(w) == "camera"
    # Asking for a mascot still gets one.
    cli._ensure_plan(w, None, "owl", None)
    assert w.plan["mascot"] == {"name": "owl"}


def test_changing_the_config_changes_an_open_plan(tmp_path, studio_root, monkeypatch):
    monkeypatch.delenv("STUDIO_MASCOT", raising=False)
    w = _work(tmp_path)
    write_json(w / "plan" / "edit.json", {"version": 1, "mascot": {"name": None}})
    _config(tmp_path, monkeypatch, 'default_presenter = "none"\n')
    assert render.bubble(w) is None and render.no_bubble_reason(w) is None
    _config(tmp_path, monkeypatch, 'default_presenter = "camera"\n')
    assert render.bubble(w) == "camera"
    # --no-mascot under a "none" default still shows the camera: the flag is a choice.
    _config(tmp_path, monkeypatch, 'default_presenter = "none"\n')
    cli._ensure_plan(w, None, None, None, no_mascot=True)
    assert render.bubble(w) == "camera"


def test_a_mascot_asked_for_in_the_environment_wins(tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, 'default_presenter = "camera"\n')
    w = _work(tmp_path)
    write_json(w / "plan" / "edit.json", {"version": 1})
    monkeypatch.setenv("STUDIO_MASCOT", "owl")
    assert "mascot" not in w.plan


def test_a_checked_draft_without_a_mascot_gets_the_camera(tmp_path, studio_root, monkeypatch, capsys):
    monkeypatch.delenv("STUDIO_MASCOT", raising=False)
    _config(tmp_path, monkeypatch, 'default_presenter = "camera"\n')
    w = _work(tmp_path)
    draft = {"version": 1, "title": "t", "program": [{"type": "source", "name": "main", "ranges": [[0, 12]]}]}
    write_json(w / "plan" / "draft.json", draft)
    cli.main(["plan", str(w.path), "--check"])
    assert "mascot" not in read_json(w / "plan" / "edit.json")
    assert w.plan["mascot"] == "none"
    assert "your camera" in capsys.readouterr().out


def test_a_default_mascot_that_is_not_installed_fails_the_check(tmp_path, studio_root, monkeypatch):
    _config(tmp_path, monkeypatch, 'default_presenter = "mascot"\ndefault_mascot = "owl"\n')
    w = _work(tmp_path)
    draft = {"version": 1, "title": "t", "program": [{"type": "source", "name": "main", "ranges": [[0, 12]]}]}
    write_json(w / "plan" / "draft.json", draft)
    with pytest.raises(SystemExit) as e:
        cli.main(["plan", str(w.path), "--check"])
    assert "'owl' is not installed" in str(e.value)


def test_without_a_camera_the_video_has_no_bubble_and_says_why(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIO_MASCOT", raising=False)
    w = _work(tmp_path, camera=False)
    write_json(w / "plan" / "edit.json", {"mascot": "none"})
    assert render.bubble(w) is None
    assert "no camera track" in render.no_bubble_reason(w)
    write_json(w / "plan" / "edit.json", {"mascot": "none", "camera": False})
    assert render.no_bubble_reason(w) is None  # no bubble by choice: nothing to explain
    w = _work(tmp_path / "b")
    write_json(w / "plan" / "edit.json", {"mascot": "none"})
    assert render.no_bubble_reason(w) is None
    w = _work(tmp_path / "c", camera=False)
    write_json(w / "plan" / "edit.json", {"mascot": {"name": "owl", "mode": "liveportrait"}})
    assert "liveportrait" in render.no_bubble_reason(w)


# ----------------------------------------------------------------------------- vertical clips


def test_a_clip_is_its_own_timeline_starting_at_zero():
    program = [
        {"type": "source", "name": "a", "ranges": [[1, 3]]},
        {"type": "card", "name": "t", "duration": 1.0},
        {"type": "source", "name": "b", "ranges": [[5, 9]]},
    ]
    tl = build_timeline(program, 12.0, [], None, Tighten(silence=False))
    sub = sub_timeline(tl, 1.5, 4.0)  # the last half of "a", the card, the first second of "b"
    assert sub["duration"] == 2.5
    a, card, b = sub["items"]
    assert a["segments"] == [{"src_start": 2.5, "src_end": 3.0, "prog_start": 0.0}]
    assert card["prog_start"] == 0.5 and card["duration"] == 1.0
    assert b["segments"] == [{"src_start": 5.0, "src_end": 6.0, "prog_start": 1.5}]
    assert [i["name"] for i in sub_timeline(tl, 4.0, 5.0)["items"]] == ["b"]


def test_the_vertical_layout_keeps_face_screen_and_captions_apart():
    caption_top = VH - CAPTION_MARGIN - 2 * 90  # two lines of 70 px captions above their margin
    assert FACE_Y >= 100  # below the phone apps' own top bar
    assert FACE_Y + FACE_H < SCREEN_Y
    assert SCREEN_Y + SCREEN_H < caption_top
    assert FACE_W < VW and FACE_W / FACE_H > 1  # wider than the bubble's square


def test_the_screen_gets_most_of_a_vertical_clip_and_the_face_stays_small():
    """Nick: "make my head smaller so people can look at the desktop better"."""
    assert SCREEN_H >= 0.5 * VH  # the screen is the clip
    assert FACE_W * FACE_H <= 0.1 * VW * SCREEN_H  # the face is a small window, not a band
    assert FACE_W * FACE_H > 0  # but it stays
    # Zoomed: the screen's text is drawn at least ~1.6x as big as fitting its width into the frame did.
    for size in ([1402, 906], [1528, 858], [1920, 1080], [2880, 1800]):
        band_w, band_h = screen_band(size)
        assert band_h == SCREEN_H and band_w % 2 == 0
        assert band_w / VW >= 1.4
    assert screen_band([600, 1000])[0] == VW  # a tall recording still fills the width


def test_the_crop_goes_where_the_screen_changes():
    energy = [0.0] * 100
    for x in range(80, 95):
        energy[x] = 5.0
    c = best_window(energy, 0.5)
    assert 0.6 <= c <= 0.8 and c * 100 + 25 >= 95  # the busy columns are inside the window
    assert best_window([0.0] * 100, 0.5) == 0.5  # nothing moves: the middle
    assert best_window([1.0] * 100, 0.5) == 0.5  # everything moves: the middle
    assert best_window([3.0] + [0.0] * 99, 0.5) == 0.25  # far left: the window hugs the edge
    assert best_window([1.0] * 10, 1.0) == 0.5  # the window is the whole screen


def test_the_crop_stays_inside_the_screen():
    assert crop_x(1524, 0.5) == (1524 - VW) // 2 // 2 * 2
    assert crop_x(1524, 0.0) == 0
    assert crop_x(1524, 1.0) == 1524 - VW
    assert crop_x(VW, 0.9) == 0
    assert all(crop_x(1752, f / 10) % 2 == 0 for f in range(11))


def test_a_clips_focus_is_a_number_held_to_the_screen():
    assert clip_focus({"focus": 0.7}) == 0.7
    assert clip_focus({"focus": 2}) == 1.0 and clip_focus({"focus": -1}) == 0.0
    assert clip_focus({}) is None and clip_focus({"focus": "left"}) is None
    assert clip_focus({"focus": True}) is None


def test_motion_ignores_pixel_noise_and_finds_the_moving_column():
    cols, rows = 4, 2
    a = bytes([10, 10, 10, 10, 10, 10, 10, 10])
    b = bytes([15, 10, 200, 10, 12, 10, 200, 10])  # +5 noise in column 0, real change in column 2
    e = column_motion([a, b, a], cols, rows)
    assert e[0] == 0 and e[1] == 0 and e[3] == 0 and e[2] > 0


def test_the_camera_crop_keeps_the_window_shape_and_the_middle():
    assert render.camera_crop(1280, 720, 368, 368) == (720, 720)  # the bubble: as before
    assert render.camera_crop(1280, 720, 600, 450) == (960, 720)
    assert render.camera_crop(640, 480, 1600, 900) == (640, 360)  # wider than the camera


@pytest.mark.skipif(not has_h264(), reason="needs ffmpeg with an H.264 encoder")
def test_a_vertical_camera_clip_renders_at_9x16(tmp_path, studio_root, monkeypatch):
    """A synthetic screen, camera and master; the 9:16 clip has the clip's length and its frames."""
    from studio.steps import clips

    monkeypatch.delenv("STUDIO_MASCOT", raising=False)

    def ff(*args):
        subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True)

    ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=640x360:r=30:d=12",
        "-pix_fmt",
        "yuv420p",
        str(tmp_path / "screen.mp4"),
    )
    ff("-f", "lavfi", "-i", "testsrc=s=320x240:r=30:d=12", "-pix_fmt", "yuv420p", str(tmp_path / "cam.mp4"))
    w = _work(tmp_path)
    write_json(w / "source.json", {**read_json(w / "source.json"), "camera": str(tmp_path / "cam.mp4")})
    program = [
        {"type": "source", "name": "a", "ranges": [[1, 4]]},
        {"type": "source", "name": "b", "ranges": [[6, 9]]},
    ]
    write_json(w / "plan" / "edit.json", {"mascot": "none", "program": program, "privacy": {"skip": True}})
    tl = build_timeline(program, 12.0, [], None, Tighten(silence=False))
    write_json(w / "cut" / "timeline.json", tl)
    master = tmp_path / "master.mp4"
    ff("-f", "lavfi", "-i", "color=c=gray:s=1920x1080:r=30:d=6", "-f", "lavfi", "-i", "sine=d=6",
       "-shortest", "-pix_fmt", "yuv420p", str(master))  # fmt: skip
    w = Work(w.path)
    assert clips.camera_vertical(w)
    ass = tmp_path / "c.ass"
    ass.write_text("[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n")
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    out = tmp_path / "v.mp4"
    cmd = clips.vertical_camera_cmd(w, master, 2.0, 4.0, ass, work_dir)  # across the cut from a to b
    graph = (work_dir / "graph-9x16.txt").read_text()
    band_w, _ = clips.screen_band([640, 360])
    assert f"scale={band_w}:{SCREEN_H}" in graph and f"crop={VW}:{SCREEN_H}:" in graph
    subprocess.run([*cmd, str(out)], check=True)
    # A focus in the plan puts the crop there without reading the screen.
    clips.vertical_camera_cmd(w, master, 2.0, 4.0, ass, work_dir, focus=0.0)
    assert f"crop={VW}:{SCREEN_H}:0:0" in (work_dir / "graph-9x16.txt").read_text()
    probe = str(Path(FFMPEG).with_name("ffprobe"))
    info = json.loads(
        subprocess.run(
            [probe, "-v", "error", "-count_frames", "-show_entries", "stream=codec_type,width,height,nb_read_frames",
             "-of", "json", str(out)], capture_output=True, text=True, check=True,
        ).stdout
    )  # fmt: skip
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert abs(int(v["nb_read_frames"]) - 60) <= 1
    assert any(s["codec_type"] == "audio" for s in info["streams"])


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_thumbnails_draw_the_face_large_with_the_camera(tmp_path, studio_root, monkeypatch):
    from studio.steps import thumbnails

    monkeypatch.delenv("STUDIO_MASCOT", raising=False)

    def ff(*args):
        subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True)

    ff("-f", "lavfi", "-i", "testsrc=s=320x240:r=30:d=12", "-pix_fmt", "yuv420p", str(tmp_path / "cam.mp4"))
    w = _work(tmp_path)
    program = [{"type": "source", "name": "a", "ranges": [[1, 7]]}]
    plan = {"mascot": "none", "program": program, "thumbnails": [{"source_time": 3.0, "text": "Hi"}]}
    write_json(w / "plan" / "edit.json", plan)
    write_json(w / "cut" / "timeline.json", build_timeline(program, 12.0, [], None, Tighten(silence=False)))
    (w / "out").mkdir(parents=True)
    ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=gray:s=1920x1080:r=30:d=6",
        "-pix_fmt",
        "yuv420p",
        str(w / "out" / "video.mp4"),
    )
    assert thumbnails.big_face(w)
    thumbnails._run(w)
    thumbs = read_json(w / "thumbs" / "thumbnails.json")["thumbnails"]
    assert thumbs[0]["face"] is True and thumbs[0]["program_time"] == 2.0
    # The face's corner holds the camera's test pattern, not the master's flat gray.
    px = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(w / "thumbs" / "thumb01.jpg"), "-vf", "crop=200:200:960:420,scale=1:1",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, check=True,
    ).stdout  # fmt: skip
    gray = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(w / "out" / "video.mp4"), "-frames:v", "1", "-vf", "crop=10:10:0:0,scale=1:1",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, check=True,
    ).stdout  # fmt: skip
    assert abs(px[0] - gray[0]) > 5


@pytest.mark.parametrize("x", ["left", "center", "right"])
@pytest.mark.parametrize("y", ["top", "center", "bottom"])
@pytest.mark.parametrize("size", [20.0, 30.0, 54.0, 80.0])
def test_the_big_thumbnail_face_covers_the_bubble(x, y, size):
    from studio.steps.thumbnails import TH, TW, face_box

    layout = {"x": x, "y": y, "size": size, "rounding": 100.0}
    fx, fy, fs, fr = face_box(layout)
    assert 0 <= fx <= TW - fs and 0 <= fy <= TH - fs
    # The master's bubble, scaled from 1920x1080 to the thumbnail, rounded outward.
    bx, by, side, br = render.bubble_geometry(layout, 1920, 1080)
    k = TW / 1920
    x0, y0, x1, y1 = int(bx * k), int(by * k), -(-(bx + side) * k // 1), -(-(by + side) * k // 1)
    assert fx <= x0 and fy <= y0 and x1 <= fx + fs and y1 <= fy + fs
    assert fr <= br * k  # corners no rounder than the bubble's, so its corner can't peek out


@pytest.mark.parametrize("x", ["left", "center", "right"])
@pytest.mark.parametrize("y", ["top", "center", "bottom"])
@pytest.mark.parametrize("size", [20.0, 30.0, 40.0, 50.0, 58.0, 80.0])
def test_a_big_thumbnail_face_never_reaches_the_text_band(x, y, size):
    from studio.steps.thumbnails import BAND, TH, face_box, face_fits

    layout = {"x": x, "y": y, "size": size, "rounding": 100.0}
    if not face_fits(layout):
        assert y == "center" or size >= 50  # these go back to the plain frame
        return
    _, fy, fs, _ = face_box(layout)
    band = (0, TH * BAND) if y == "bottom" else (TH * (1 - BAND), TH)
    assert fy >= band[1] or fy + fs <= band[0]
