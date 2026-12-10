"""The platform adapters: default folders per OS, the file lock, the encoder choice, OCR parsing,
Whisper model names and process helpers. Pure where possible: sys.platform and the environment
are monkeypatched, and ffmpeg's output is a fake."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from studio import config, encoders, ocr, platforms, whisper_worker

# ----------------------------------------------------------------------------- default folders


@pytest.fixture
def clean_env(monkeypatch):
    for k in (
        "STUDIO_ROOT",
        "STUDIO_LOCK",
        "STUDIO_MASCOTS",
        "XDG_VIDEOS_DIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_macos_keeps_movies_studio(clean_env, tmp_path):
    clean_env.setattr(sys, "platform", "darwin")
    assert platforms.default_studio_root(tmp_path) == tmp_path / "Movies" / "studio"
    assert platforms.cap_recordings_dir(tmp_path) == (
        tmp_path / "Library" / "Application Support" / "so.cap.desktop" / "recordings"
    )
    assert platforms.config_dir(tmp_path) == tmp_path / ".config" / "studio"


def test_linux_uses_xdg_videos_or_videos(clean_env, tmp_path):
    clean_env.setattr(sys, "platform", "linux")
    clean_env.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert platforms.default_studio_root(tmp_path) == tmp_path / "Videos" / "studio"
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "user-dirs.dirs").write_text('XDG_VIDEOS_DIR="$HOME/Filme"\n')
    assert platforms.default_studio_root(tmp_path) == tmp_path / "Filme" / "studio"
    clean_env.setenv("XDG_VIDEOS_DIR", str(tmp_path / "vids"))
    assert platforms.default_studio_root(tmp_path) == tmp_path / "vids" / "studio"
    assert platforms.config_dir(tmp_path) == tmp_path / "cfg" / "studio"


def test_windows_uses_the_profile_videos_folder(clean_env, tmp_path):
    clean_env.setattr(sys, "platform", "win32")
    clean_env.setenv("USERPROFILE", str(tmp_path / "me"))
    clean_env.setenv("APPDATA", str(tmp_path / "roaming"))
    assert platforms.default_studio_root(tmp_path) == tmp_path / "me" / "Videos" / "studio"
    assert platforms.cap_recordings_dir(tmp_path) == tmp_path / "roaming" / "so.cap.desktop" / "recordings"
    assert platforms.config_dir(tmp_path) == tmp_path / "roaming" / "studio"
    assert platforms.exe("rhubarb") == "rhubarb.exe" and platforms.exe("x.exe") == "x.exe"
    assert platforms.venv_python(Path("v")) == Path("v") / "Scripts" / "python.exe"


def test_the_environment_still_wins(clean_env, tmp_path):
    clean_env.setattr(sys, "platform", "linux")
    clean_env.setenv("STUDIO_ROOT", str(tmp_path / "root"))
    assert config.studio_root() == tmp_path / "root"
    assert config.mascots_dir() == tmp_path / "root" / "mascots"
    clean_env.setenv("STUDIO_LOCK", str(tmp_path / "x.lock"))
    assert config.lock_path() == tmp_path / "x.lock"


# ----------------------------------------------------------------------------- the file lock


def test_the_lock_is_exclusive_across_open_files(tmp_path):
    p = tmp_path / "a.lock"
    with open(p, "a+") as one, open(p, "a+") as two:
        assert platforms.lock(one, blocking=False)
        assert not platforms.lock(two, blocking=False)
        platforms.unlock(one)
        assert platforms.lock(two, blocking=False)
        platforms.unlock(two)


def test_the_lock_takes_descriptors_and_is_freed_by_a_dead_process(tmp_path):
    import os

    p = tmp_path / "b.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys,time; from studio import platforms; f=open(sys.argv[1],'a+'); platforms.lock(f);"
         " print('locked', flush=True); time.sleep(30)", str(p)],
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert holder.stdout and holder.stdout.readline().strip() == "locked"
        fd = os.open(p, os.O_RDWR | os.O_CREAT)
        try:
            assert not platforms.lock(fd, blocking=False)
            holder.kill()
            holder.wait()
            assert platforms.lock(fd, blocking=True)
            platforms.unlock(fd)
        finally:
            os.close(fd)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()


# ----------------------------------------------------------------------------- processes


def test_detached_processes_per_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert platforms.detached() == {"start_new_session": True}
    assert platforms.background() == {"start_new_session": True}
    monkeypatch.setattr(sys, "platform", "win32")
    assert platforms.detached() == {"creationflags": 0x200}  # CREATE_NEW_PROCESS_GROUP
    assert platforms.background() == {"creationflags": 0x200 | 0x08000000}  # ... | CREATE_NO_WINDOW


def test_exit_signals_exist_here():
    import signal

    sigs = platforms.exit_signals()
    assert signal.SIGTERM in sigs and all(isinstance(s, int) for s in sigs)


def test_kill_tree_stops_a_detached_child():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **platforms.detached())
    platforms.kill_tree(proc, grace=5)
    assert proc.poll() is not None


def test_pid_alive_and_command_line():
    import os

    assert platforms.pid_alive(os.getpid())
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert platforms.pid_alive(proc.pid)
        if sys.platform != "win32":  # without psutil, Windows can't read another's command line
            assert "time.sleep" in platforms.command_line(proc.pid)
    finally:
        proc.kill()
        proc.wait()
    assert not platforms.pid_alive(proc.pid)


def test_memory_numbers_are_sane():
    total = platforms.total_memory()
    avail = platforms.available_memory()
    assert total > 256 * 2**20 and 0 <= avail <= total * 1.05
    assert platforms.peak_rss_self() >= 0


def test_the_browser_is_opened_with_webbrowser(monkeypatch):
    opened = []
    monkeypatch.setattr(platforms.webbrowser, "open", lambda url, new=0: opened.append(url))
    platforms.open_url("http://127.0.0.1:1/?token=x")
    assert opened == ["http://127.0.0.1:1/?token=x"]


# ----------------------------------------------------------------------------- the encoder

ENCODERS = """Encoders:
 V..... = Video
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 V....D h264_nvenc           NVIDIA NVENC H.264 encoder (codec h264)
 V....D h264_qsv             H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (Intel Quick Sync Video acceleration) (codec h264)
 V....D h264_vaapi           H.264/AVC (VAAPI) (codec h264)
 V....D h264_videotoolbox    VideoToolbox H.264 Encoder (codec h264)
 A....D aac                  AAC (Advanced Audio Coding)
"""


def test_encoder_names_are_read_from_ffmpeg():
    assert {"libx264", "h264_nvenc", "h264_qsv", "h264_vaapi", "h264_videotoolbox", "aac"} <= encoders.listed(
        ENCODERS
    )
    assert "Video" not in encoders.listed(ENCODERS)


def test_videotoolbox_only_on_macos():
    assert encoders.choose(ENCODERS, "darwin").kind == "videotoolbox"
    assert encoders.choose(ENCODERS, "linux").kind == "nvenc"
    assert encoders.choose(ENCODERS, "win32").kind == "nvenc"


def test_a_listed_gpu_encoder_that_fails_its_test_is_skipped():
    no_nvidia = lambda enc: enc.kind != "nvenc"  # noqa: E731
    assert encoders.choose(ENCODERS, "linux", works=no_nvidia).kind == "qsv"
    only_vaapi = lambda enc: enc.kind == "vaapi"  # noqa: E731
    assert encoders.choose(ENCODERS, "linux", works=only_vaapi).kind == "vaapi"
    assert encoders.choose(ENCODERS, "win32", works=only_vaapi).kind == "x264"  # no VA-API on Windows
    assert encoders.choose(ENCODERS, "darwin", works=lambda enc: False).kind == "x264"


def test_software_when_ffmpeg_has_no_gpu_encoder():
    plain = "\n".join(line for line in ENCODERS.splitlines() if "h264_" not in line)
    assert encoders.choose(plain, "darwin") == encoders.SOFTWARE
    with pytest.raises(SystemExit, match="H.264"):
        encoders.choose(plain.replace("libx264", "libnothing"), "linux")


def test_the_encoder_can_be_forced():
    assert encoders.choose(ENCODERS, "darwin", forced="x264").kind == "x264"
    assert encoders.choose(ENCODERS, "linux", forced="h264_qsv").kind == "qsv"
    with pytest.raises(SystemExit):
        encoders.choose(ENCODERS, "linux", forced="av1")
    with pytest.raises(SystemExit, match="no h264_nvenc"):
        encoders.choose("V....D libx264  x", "linux", forced="nvenc")


def test_rate_control_keeps_quality_equivalent():
    vt = encoders.Encoder("videotoolbox", "h264_videotoolbox")
    assert vt.args("10M", maxrate="16M", bufsize="24M", profile="high") == [
        "-c:v", "h264_videotoolbox", "-b:v", "10M", "-maxrate", "16M", "-bufsize", "24M", "-profile:v", "high",
    ]  # fmt: skip
    assert vt.args("8M") == ["-c:v", "h264_videotoolbox", "-b:v", "8M"]  # exactly as before
    x = encoders.SOFTWARE.args("8M")
    assert x[:2] == ["-c:v", "libx264"] and "-crf" in x and x[x.index("-maxrate") + 1] == "12M"
    nv = encoders.Encoder("nvenc", "h264_nvenc").args("10M", maxrate="16M")
    assert nv[nv.index("-b:v") + 1] == "10M" and nv[nv.index("-bufsize") + 1] == "24M"
    va = encoders.Encoder("vaapi", "h264_vaapi")
    assert va.global_args()[0] == "-vaapi_device" and va.upload_filter().endswith("hwupload")
    assert vt.decode_args() == ["-hwaccel", "videotoolbox"] and encoders.SOFTWARE.decode_args() == []


def test_this_machine_has_an_encoder():
    try:
        enc = encoders.h264()
    except SystemExit:
        pytest.skip("no ffmpeg with an H.264 encoder here")
    if sys.platform != "darwin":
        assert enc.kind != "videotoolbox"


# ----------------------------------------------------------------------------- ffmpeg and filters


def test_ffmpeg_is_found_and_missing_filters_say_how_to_install(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ffmpeg_major", lambda ff: 6)
    with pytest.raises(SystemExit, match="ffmpeg 7 or newer"):
        config.check_ffmpeg("ffmpeg")
    monkeypatch.setattr(config, "ffmpeg_major", lambda ff: None)  # a git build: no number to check
    monkeypatch.setattr(config, "ffmpeg_filters", lambda ff: frozenset({"scale", "drawtext"}))
    with pytest.raises(SystemExit) as e:
        config.check_ffmpeg("ffmpeg")
    msg = str(e.value)
    assert "subtitles" in msg and "apt install ffmpeg" in msg and "winget" in msg and "brew" in msg
    monkeypatch.setattr(config, "ffmpeg_filters", lambda ff: frozenset({"subtitles", "drawtext"}))
    config.check_ffmpeg("ffmpeg")


def test_the_ffmpeg_on_path_comes_first(monkeypatch, tmp_path):
    fake = tmp_path / "ffmpeg"
    fake.write_text("")
    config._pick_ffmpeg.cache_clear()
    monkeypatch.setattr(config, "missing_filters", lambda ff: [])
    try:
        assert config._pick_ffmpeg(None, str(fake)) == str(fake)
        assert config._pick_ffmpeg(str(fake), None) == str(fake)
    finally:
        config._pick_ffmpeg.cache_clear()


# ----------------------------------------------------------------------------- OCR and Whisper

TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    "1\t1\t0\t0\t0\t0\t0\t0\t1000\t500\t-1\t\n"
    "4\t1\t1\t1\t1\t0\t100\t50\t300\t20\t-1\t\n"
    "5\t1\t1\t1\t1\t1\t100\t50\t120\t20\t96.5\tContact\n"
    "5\t1\t1\t1\t1\t2\t230\t52\t170\t18\t90.5\tsomeone@example.com\n"
    "5\t1\t2\t1\t1\t1\t10\t400\t50\t25\t80\tnext\n"
    "5\t1\t2\t1\t1\t2\t70\t400\t50\t25\t-1\t \n"
)


def test_tesseract_lines_come_back_shaped_like_vision():
    lines = ocr.parse_tsv(TSV)
    assert [t for t, _c, _b in lines] == ["Contact someone@example.com", "next"]
    text, conf, (x, y, w, h) = lines[0]
    assert conf == pytest.approx(0.935)
    # fractions of the image, origin at the bottom left (Vision's convention)
    assert (x, w) == pytest.approx((0.1, 0.3)) and (y, h) == pytest.approx((1 - 70 / 500, 20 / 500))
    assert ocr.parse_tsv("") == [] and ocr.parse_tsv("garbage") == []


def test_no_ocr_engine_is_an_import_error_with_install_steps(monkeypatch):
    monkeypatch.setattr(ocr, "backend", lambda: None)
    with pytest.raises(ImportError, match="tesseract"):
        ocr.recognize(Path("x.jpg"))


def test_whisper_model_names_map_to_faster_whisper():
    assert whisper_worker.faster_model_name("mlx-community/whisper-large-v3-turbo") == "large-v3-turbo"
    assert whisper_worker.faster_model_name("mlx-community/whisper-small-mlx") == "small"
    assert whisper_worker.faster_model_name("distil-large-v3") == "distil-large-v3"


def test_whisper_backend_can_be_forced(monkeypatch):
    monkeypatch.setenv("STUDIO_WHISPER_BACKEND", "faster")
    assert whisper_worker.backend() == "faster"


def test_windows_python_workers_count_as_heavy():
    from studio.heavy import _other_heavy_from_table, is_script_run

    cmd = r"C:\Users\x\tools\video-venv\Scripts\python.exe C:\x\studio\whisper_worker.py in.wav"
    assert is_script_run(cmd, "whisper_worker")
    assert is_script_run(
        r'"C:\Program Files\Python311\python.exe" C:\x\studio\lp_worker.py j.json', "lp_worker"
    )
    assert not is_script_run(r"C:\x\notepad.exe C:\x\studio\lp_worker.py", "lp_worker")
    table = [
        (999_001, 1, "ffmpeg.exe", r"C:\ffmpeg\bin\ffmpeg.exe -i a.mp4"),
        (999_002, 1, "python.exe", cmd),
    ]
    found = _other_heavy_from_table(table)
    assert any(f.startswith("999001 ") for f in found) and any(f.startswith("999002 ") for f in found)


def test_windows_stop_reaches_children_after_the_leader_exits(monkeypatch):
    class Kid:
        def __init__(self):
            self.pid, self.alive, self.how = 42, True, None

        def is_running(self):
            return self.alive

        def status(self):
            return "running"

        def terminate(self):
            self.how, self.alive = "terminate", False

        def kill(self):
            self.how, self.alive = "kill", False

    class Gone:
        pid = 7

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    kid = Kid()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platforms, "_descendants", lambda proc: [kid] if kid.alive else [])
    platforms.kill_tree(Gone(), grace=0.5)
    assert kid.how == "terminate" and not kid.alive
