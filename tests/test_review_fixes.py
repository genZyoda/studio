"""Regression tests for review findings on the first version (all synthetic)."""

from __future__ import annotations

import array
import http.client
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

from studio import steps
from studio.steps import Step
from studio.steps.audio import _copy_faded
from studio.steps.clips import _first_part
from studio.steps.mascot import plan_chunks
from studio.subtitles import Cue, corrected
from studio.timeline import Tighten, build_timeline
from studio.workdir import Work, write_json

from .conftest import FFMPEG, posix_only

needs_pgrep = pytest.mark.skipif(not shutil.which("pgrep"), reason="pgrep (macOS, Linux)")


def _hook_then_body():
    program = [
        {"type": "source", "name": "hook", "ranges": [[100, 104]]},
        {"type": "source", "name": "body", "ranges": [[10, 30]]},
    ]
    return build_timeline(program, 200.0, [], None, Tighten(silence=False))


def test_a_chunk_never_runs_backwards_in_the_recording():
    chunks = plan_chunks(_hook_then_body(), 20, None)
    for c in chunks:
        assert len({c["part"]}) == 1
        for (_, b), (a2, _) in zip(c["ranges"], c["ranges"][1:], strict=False):
            assert a2 >= b - 1e-6
    assert chunks[0]["ranges"] == [[100, 104]]
    assert abs(sum(c["dur"] for c in chunks) - 24) < 1e-6


def test_a_clip_without_a_part_stays_in_the_first_part_that_uses_it():
    program = [
        {"type": "source", "name": "hook", "ranges": [[50, 55]]},
        {"type": "source", "name": "body", "ranges": [[0, 100]]},
    ]
    tl = build_timeline(program, 200.0, [], None, Tighten(silence=False))
    assert _first_part(tl, 51, 54) == "hook"
    assert _first_part(tl, 70, 80) == "body"


def test_an_input_changed_during_a_run_leaves_the_step_stale(tmp_path, studio_root):
    w = Work(tmp_path / "w")
    write_json(w / "source.json", {"screen": ""})
    src = w / "in.txt"
    src.write_text("v1")

    def run(work: Work) -> None:
        src.write_text("v2")  # e.g. the owner saves a review decision while the render runs
        (work / "out.txt").write_text("done")

    steps.REGISTRY["_probe"] = Step(
        name="_probe", summary="probe", run=run, inputs=lambda w: [src], outputs=lambda w: [w / "out.txt"]
    )
    try:
        steps.run_step(w, "_probe")
        assert steps.state(w, "_probe")[0] == "stale"
    finally:
        del steps.REGISTRY["_probe"]


def test_privacy_caches_reset_when_settings_or_recording_change(tmp_path):
    from studio.steps.privacy import _reset_if_stale

    w = Work(tmp_path / "w")
    (w / "privacy" / "frames").mkdir(parents=True)
    _reset_if_stale(w, "key-a")
    (w / "privacy" / "hits.jsonl").write_text('{"file": "000001.jpg", "t": 0, "hits": []}\n')
    (w / "privacy" / "frames.json").write_text("[]")
    _reset_if_stale(w, "key-a")
    assert (w / "privacy" / "hits.jsonl").exists()
    _reset_if_stale(w, "key-b")  # a new private term, rules version or recording
    assert not (w / "privacy" / "hits.jsonl").exists()
    assert not (w / "privacy" / "frames.json").exists()


def test_audio_fades_only_the_ends_and_streams_in_blocks(tmp_path):
    src, out = tmp_path / "in.wav", tmp_path / "out.wav"
    with wave.open(str(src), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(1000)
        f.writeframes(array.array("h", [1000] * 500).tobytes())
    with wave.open(str(src), "rb") as s, wave.open(str(out), "wb") as o:
        o.setnchannels(1)
        o.setsampwidth(2)
        o.setframerate(1000)
        _copy_faded(s, o, 100, 300, 500, fade=10, block=7)  # blocks smaller than the fade
    with wave.open(str(out), "rb") as f:
        data = array.array("h", f.readframes(f.getnframes()))
    assert len(data) == 300
    assert data[0] == 0 and data[5] == 500 and data[150] == 1000 and data[-1] == 0
    assert list(data[10:290]) == [1000] * 280


def test_caption_name_fixes():
    cs = [Cue(0, 1, "i use cloud code and t3 code"), Cue(1, 2, "cloud-native stays")]
    corrected(cs, {"cloud code": "Claude Code", "t3 code": "T3 Code", "cloud": "Claude"})
    assert cs[0].text == "i use Claude Code and T3 Code"
    assert cs[1].text == "cloud-native stays"


@pytest.fixture
def review_server(tmp_path):
    from studio import review

    w = Work(tmp_path / "w")
    screen = tmp_path / "screen.mp4"
    screen.write_bytes(b"x" * 1000)
    write_json(w / "source.json", {"screen": str(screen)})
    (w / "privacy").mkdir(parents=True)
    (w / "privacy" / "report.html").write_text("<html>report</html>")
    started = {}
    orig = review.ThreadingHTTPServer

    class Capture(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            started["srv"] = self

    review.ThreadingHTTPServer = Capture
    printed = []
    review.print = lambda *a, **k: printed.append(a[0])  # type: ignore[attr-defined]
    t = threading.Thread(target=review.serve, args=(w,), kwargs={"open_browser": False}, daemon=True)
    t.start()
    for _ in range(100):
        if printed:
            break
        time.sleep(0.05)
    review.ThreadingHTTPServer = orig
    del review.print
    port = started["srv"].server_address[1]
    token = printed[0].split("token=")[1].split()[0]
    yield port, token
    started["srv"].shutdown()


def _get(port, path, host=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    c.request("GET", path, headers=h)
    r = c.getresponse()
    return r.status, r.getheader("set-cookie"), r.read()


def test_review_server_needs_the_token_everywhere_and_its_own_host(review_server):
    port, token = review_server
    assert _get(port, "/media/screen")[0] == 403
    assert _get(port, "/")[0] == 403
    assert _get(port, f"/?token={token}", host=f"evil.example:{port}")[0] == 403
    status, cookie, body = _get(port, f"/?token={token}")
    assert status == 200 and b"Needs you" in body and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    jar = cookie.split(";")[0]
    status, _, body = _get(port, "/media/screen", headers={"Cookie": jar, "Range": "bytes=-10"})
    assert status == 206 and len(body) == 10
    assert _get(port, "/media/screen", headers={"Cookie": jar, "Range": "bytes=5000-"})[0] == 416
    assert _get(port, "/media/screen", headers={"Cookie": jar.split("=")[0] + "=wrong"})[0] == 403


@needs_pgrep
def test_tool_paths_under_the_studio_folder_still_count_as_heavy(monkeypatch):
    """A leftover render ffmpeg (its paths are under ~/Movies/studio) must block the next step."""
    from studio import heavy

    def fake_run(cmd, capture_output=True, text=True):
        class R:
            stdout = ""

        r = R()
        if cmd == ["pgrep", "-x", "ffmpeg"]:
            r.stdout = "99999\n"
        return r

    monkeypatch.setattr(heavy.subprocess, "run", fake_run)
    assert heavy.other_heavy_processes() == ["99999 ffmpeg"]


def test_python_workers_count_as_heavy_whatever_the_python_build():
    from studio.heavy import is_script_run

    fw = "/opt/homebrew/Cellar/python@3.11/3.11.9/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python"
    assert is_script_run(
        f"{fw} /Users/x/studio/studio/lp_worker.py /Users/x/Movies/studio/a/mascot/lp-jobs.json", "lp_worker"
    )
    assert is_script_run(
        "/Users/x/tools/video-venv/bin/python /x/studio/whisper_worker.py in.wav", "whisper_worker"
    )
    assert is_script_run("/Users/x/My Tools/venv/bin/python3.13 -u inference.py -s a.png", "inference.py")
    assert not is_script_run("vim /x/studio/lp_worker.py", "lp_worker")
    assert not is_script_run("/usr/bin/python3 -m pytest tests/test_lp_worker_stuff.py", "lp_worker")  # fmt: skip


@posix_only
def test_kill_group_waits_for_the_whole_group(tmp_path):
    """/usr/bin/time exits at once on SIGTERM; the tool under it may take a while to stop."""
    from studio import heavy

    slow = (
        "import signal,time,os,sys; signal.signal(signal.SIGTERM, lambda *a: (time.sleep(1.5), sys.exit(0)));"
        f"open({str(tmp_path / 'pid')!r},'w').write(str(os.getpid())); time.sleep(60)"
    )
    proc = subprocess.Popen([*heavy.time_prefix(), sys.executable, "-c", slow], start_new_session=True)
    for _ in range(100):
        if (tmp_path / "pid").exists() and (tmp_path / "pid").read_text():
            break
        time.sleep(0.1)
    child = int((tmp_path / "pid").read_text())
    heavy.kill_group(proc, grace=10)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_frame_numbers_that_restart_are_refused():
    from studio.steps.privacy import frame_times

    log = "n:   0 pts: 0 pts_time:0 \nn:   1 pts: 3 pts_time:1.5 \nn:   0 pts: 9 pts_time:4.5 \n"
    with pytest.raises(SystemExit):
        frame_times(log)


FF = FFMPEG or "ffmpeg"
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="no ffmpeg")


def _colors(path: Path) -> list[str]:
    """'r' or 'g' per frame, from the mean colour of a 1x1 scale."""
    raw = subprocess.run(
        [FF, "-v", "error", "-i", str(path), "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    ).stdout
    return ["r" if raw[i] > raw[i + 1] else "g" for i in range(0, len(raw), 3)]


@needs_ffmpeg
@pytest.mark.parametrize("gop", [1, 600])
def test_a_cut_never_shows_screen_content_before_it_appeared(tmp_path, gop):
    """A still screen (red) from 0 s, new content (green) from 10 s; a part over [6, 11)
    must be 4 s of red then 1 s of green, never green early (its blur would start late)."""
    from studio import media

    vfr = tmp_path / "vfr.mp4"
    subprocess.run(
        [FF, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x36:r=30:d=10",
         "-f", "lavfi", "-i", "color=c=green:s=64x36:r=30:d=2",
         "-filter_complex", "[0:v]select='eq(n,0)'[a];[1:v]null[b];"
         "[a][b]concat=n=2:v=1:a=0,setpts='if(eq(N,0),0,if(eq(N,1),10/TB,(10+(N-1)/30)/TB))'",
         "-fps_mode", "vfr", "-g", str(gop), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vfr)],
        check=True,
    )  # fmt: skip
    out = tmp_path / "o.mp4"
    subprocess.run(
        [FF, "-v", "error", "-y", *media.seek_args(6, 11), "-i", str(vfr), "-vf", media.cfr_chain(6, 11, 30),
         str(out)],
        check=True,
    )  # fmt: skip
    c = _colors(out)
    assert len(c) == 150
    assert c[:118] == ["r"] * 118 and c[-28:] == ["g"] * 28


@posix_only
def test_stopping_make_stops_the_running_step(studio_root, tmp_path, monkeypatch):
    """SIGTERM to `studio make` must stop the step process, not only /usr/bin/time."""
    marker = tmp_path / "step.pid"
    code = f"""
import os, sys, time
from pathlib import Path
from studio import heavy, steps
from studio.workdir import Work
heavy.exit_on_sigterm()
w = Work(Path({str(tmp_path / "w")!r}))
real = steps.subprocess.Popen
def popen(cmd, **kw):
    cmd = [sys.executable, "-c", "import os,time; open({str(marker)!r},'w').write(str(os.getpid())); time.sleep(60)"]
    return real(cmd, **kw)
steps.subprocess.Popen = popen
steps.state = lambda work, name: ("todo", "")
steps.run_isolated(w, "kit")
"""
    proc = subprocess.Popen([sys.executable, "-c", code])
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.1)
    child = int(marker.read_text())
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=60)
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


@needs_pgrep
def test_auto_editor_counts_as_a_binary_or_a_script(monkeypatch):
    from studio import heavy

    def fake_run(cmd, capture_output=True, text=True):
        class R:
            stdout = ""

        r = R()
        if cmd == ["pgrep", "-x", "auto-editor"]:
            r.stdout = "4242\n"
        if cmd == ["pgrep", "-fl", "auto-editor"]:
            r.stdout = "4243 /opt/x/venv/bin/python3.12 /opt/x/venv/bin/auto-editor a.wav\n"
        return r

    monkeypatch.setattr(heavy.subprocess, "run", fake_run)
    found = heavy.other_heavy_processes()
    assert "4242 auto-editor" in found and any(f.startswith("4243 ") for f in found)


@needs_ffmpeg
def test_privacy_sampling_survives_a_screen_size_change(tmp_path):
    from studio.steps.privacy import MAX_GAP_FRAMES, frame_times, scan_filter

    clip = tmp_path / "resize.mkv"
    # a recording whose size changes partway: two sizes joined without re-encoding
    a, b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    for f, size in ((a, "302x196"), (b, "384x216")):
        subprocess.run(
            [FF, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=2:d=3", "-c:v", "ffv1", str(f)],
            check=True,
        )  # fmt: skip
    lst = tmp_path / "l.txt"
    lst.write_text(f"file '{a}'\nfile '{b}'\n")
    subprocess.run([FF, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(clip)],
                   check=True)  # fmt: skip
    out = tmp_path / "f"
    out.mkdir()
    r = subprocess.run(
        [FF, "-v", "info", "-y", "-reinit_filter", "0", "-i", str(clip),
         "-vf", scan_filter([302, 196], 2, 128).replace(f"mpdecimate=max={MAX_GAP_FRAMES},", ""),
         "-fps_mode", "passthrough", str(out / "%06d.png")],
        capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr[-500:]
    files = sorted(out.glob("*.png"))
    assert len(files) == 12 and len(frame_times(r.stderr)) == 12


def _two_size_clip(tmp_path: Path) -> Path:
    """6 s at 320x200, then 6 s at 400x224, joined without re-encoding (30 fps)."""
    a, b, clip = tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "two.mp4"
    for f, size in ((a, "320x200"), (b, "400x224")):
        subprocess.run(
            [FF, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=30:d=6",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(f)],
            check=True,
        )  # fmt: skip
    lst = tmp_path / "l.txt"
    lst.write_text(f"file '{a}'\nfile '{b}'\n")
    subprocess.run([FF, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(clip)],
                   check=True)  # fmt: skip
    return clip


@needs_ffmpeg
def test_render_keeps_every_frame_when_the_screen_size_changes(tmp_path):
    from studio.steps.render import build_graph

    clip = _two_size_clip(tmp_path)
    w = Work(tmp_path / "w")
    write_json(w / "source.json", {"screen": str(clip), "screen_size": [320, 200], "camera": None})
    program = [
        {"type": "source", "name": "a", "ranges": [[1, 3]]},
        {"type": "source", "name": "b", "ranges": [[4, 9]]},  # spans the size change at 6 s
        {"type": "source", "name": "c", "ranges": [[10, 11]]},
    ]
    tl = build_timeline(program, 12.0, [], None, Tighten(silence=False))
    boxes = [{"x": 10, "y": 10, "w": 50, "h": 20, "spans": [[0.0, 12.0]]}]
    (tmp_path / "cards").mkdir()
    inputs, graph, _ = build_graph(w, tl, {"width": 640, "height": 360}, boxes, tmp_path / "cards")
    out = tmp_path / "o.mp4"
    subprocess.run(
        [FF, "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[base]", "-c:v", "libx264", str(out)],
        check=True,
    )  # fmt: skip
    n = subprocess.run(
        [shutil.which("ffprobe") or str(Path(FF).with_name("ffprobe")), "-v", "error", "-count_frames",
         "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    assert int(n) == (2 + 5 + 1) * 30


@needs_ffmpeg
def test_many_ranges_still_parse_in_ffmpeg(tmp_path):
    """A part with hundreds of kept ranges: the select expression must stay within ffmpeg's
    nesting limit (a flat a+b+c... of 118 terms failed to parse)."""
    from studio import config, media

    ranges = [(i * 0.02, i * 0.02 + 0.01) for i in range(300)]
    expr = media.between(ranges)
    out = subprocess.run(
        [config.tools().ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=s=16x16:r=100:d=6",
         "-vf", f"select='{expr}'", "-f", "null", "-"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert out.returncode == 0, out.stderr[-300:]
    assert media.between([]) == "0" and media.between([(1, 2)]).startswith("between(")
