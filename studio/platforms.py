"""Everything that differs between macOS, Linux and Windows, behind small functions.

The rest of studio asks this module instead of checking `sys.platform` itself:

- default folders (the studio root, Cap's recordings, a venv's python, an executable's name);
- file locks (fcntl on macOS and Linux, msvcrt on Windows);
- starting a detached process and stopping a process with everything it started;
- whether a pid is alive and what its command line is;
- how much memory the machine has and how much is free;
- opening a link in the browser.

Every function takes the platform from `sys.platform` at call time, so tests can monkeypatch it.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import time
import webbrowser
from collections.abc import Iterator
from pathlib import Path
from typing import IO

GB = 1024**3


def is_windows() -> bool:
    return sys.platform == "win32"


def is_macos() -> bool:
    return sys.platform == "darwin"


# ----------------------------------------------------------------------------- folders


def _xdg_videos_dir(home: Path) -> Path | None:
    """Linux: $XDG_VIDEOS_DIR, else the XDG_VIDEOS_DIR line of ~/.config/user-dirs.dirs."""
    env = os.environ.get("XDG_VIDEOS_DIR")
    if env:
        return Path(env).expanduser()
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "user-dirs.dirs"
    try:
        text = cfg.read_text()
    except (OSError, UnicodeDecodeError):
        return None
    m = re.search(r'^XDG_VIDEOS_DIR="?([^"\n]+)"?', text, re.M)
    if not m:
        return None
    value = m.group(1).replace("$HOME", str(home))
    p = Path(value).expanduser()
    return p if p != home else None  # "$HOME" means the folder is switched off


def videos_dir(home: Path | None = None) -> Path:
    """The user's Videos folder: ~/Movies on macOS, XDG's videos folder (else ~/Videos) on Linux,
    %USERPROFILE%\\Videos on Windows."""
    home = home or Path.home()
    if is_macos():
        return home / "Movies"
    if is_windows():
        profile = os.environ.get("USERPROFILE")
        return (Path(profile) if profile else home) / "Videos"
    return _xdg_videos_dir(home) or home / "Videos"


def default_studio_root(home: Path | None = None) -> Path:
    """<Videos>/studio. macOS keeps ~/Movies/studio, so existing work folders stay where they are."""
    return videos_dir(home) / "studio"


def config_dir(home: Path | None = None) -> Path:
    """Where the owner's studio settings live: ~/.config/studio on macOS and Linux (or
    $XDG_CONFIG_HOME/studio), %APPDATA%\\studio on Windows."""
    home = home or Path.home()
    if is_windows():
        appdata = os.environ.get("APPDATA")
        return (Path(appdata) if appdata else home / "AppData" / "Roaming") / "studio"
    xdg = os.environ.get("XDG_CONFIG_HOME") if not is_macos() else None
    return (Path(xdg) if xdg else home / ".config") / "studio"


def cap_recordings_dir(home: Path | None = None) -> Path:
    """Cap's (cap.so) recordings folder. Cap ships for macOS and Windows; on Linux there is none,
    and this returns where it would be, so a missing folder reads as "no Cap recordings"."""
    home = home or Path.home()
    if is_windows():
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "so.cap.desktop" / "recordings"
    if is_macos():
        return home / "Library" / "Application Support" / "so.cap.desktop" / "recordings"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else home / ".local" / "share") / "so.cap.desktop" / "recordings"


def exe(name: str) -> str:
    """An executable's file name on this platform (`.exe` on Windows)."""
    return name + ".exe" if is_windows() and not name.lower().endswith(".exe") else name


def venv_python(venv: Path) -> Path:
    """The python inside a virtual environment: bin/python, or Scripts\\python.exe on Windows."""
    return venv / "Scripts" / "python.exe" if is_windows() else venv / "bin" / "python"


# ----------------------------------------------------------------------------- file locks


def lock(fh: IO | int, blocking: bool = True) -> bool:
    """Take an exclusive lock on an open file (an object or a descriptor). Returns False when
    `blocking` is off and someone else holds it. Released by unlock() or by closing the file.

    macOS and Linux: flock (the whole file, released when the process dies). Windows: msvcrt
    locks the first byte, also released when the process dies."""
    fd = fh if isinstance(fh, int) else fh.fileno()
    if is_windows():
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                return True
            except OSError:
                if not blocking:
                    return False
                time.sleep(0.1)  # LK_LOCK gives up after 10 s; poll for as long as it takes
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


def unlock(fh: IO | int) -> None:
    fd = fh if isinstance(fh, int) else fh.fileno()
    if is_windows():
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return
    import fcntl

    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def locked(fh: IO | int) -> Iterator[None]:
    """Hold an exclusive lock on an open file for the block (waiting for it if needed)."""
    lock(fh)
    try:
        yield
    finally:
        unlock(fh)


def open_read(path: Path | str) -> int:
    """A read-only descriptor that doesn't stop the file being renamed over or deleted while it's
    open (POSIX always allows that; on Windows the file is opened with FILE_SHARE_DELETE), so a
    render can swap a new video in while the review page still streams the old one."""
    if not is_windows():
        return os.open(path, os.O_RDONLY)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    create = ctypes.windll.kernel32.CreateFileW  # type: ignore[attr-defined]
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]  # fmt: skip
    generic_read, share_all, open_existing, normal = 0x80000000, 0x7, 3, 0x80
    handle = create(str(path), generic_read, share_all, None, open_existing, normal, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError()  # type: ignore[attr-defined]
    return msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))  # type: ignore[attr-defined]


# ----------------------------------------------------------------------------- processes


def detached() -> dict:
    """Popen keyword arguments for a process in a group of its own, so stopping studio (or
    closing its terminal) doesn't reach it, and kill_tree() can stop it with all its children."""
    if is_windows():
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        return {"creationflags": flags}
    return {"start_new_session": True}


def background() -> dict:
    """Popen keyword arguments for a server or hook that outlives the command that started it."""
    if is_windows():
        # A hidden console rather than none (DETACHED_PROCESS): with no console, every program the
        # server runs (ffmpeg, an auto-make) would open a window of its own, and CTRL_BREAK_EVENT
        # couldn't reach them.
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0x08000000
        )
        return {"creationflags": flags}
    return {"start_new_session": True}


def _descendants(proc: subprocess.Popen) -> list:
    """Windows: the processes a process started (psutil), so they can be stopped after it exits."""
    ps = _psutil()
    if not ps:
        return []
    try:
        return ps.Process(proc.pid).children(recursive=True)
    except Exception:  # noqa: BLE001  (already gone)
        return []


def _group_alive(proc: subprocess.Popen, kids: list | None = None) -> bool:
    if is_windows():
        return proc.poll() is None or any(_kid_running(k) for k in kids or [])
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _kid_running(k) -> bool:
    try:
        return k.is_running() and k.status() != "zombie"
    except Exception:  # noqa: BLE001
        return False


def _signal_group(proc: subprocess.Popen, hard: bool, kids: list | None = None) -> bool:
    """Ask (or force) a process started with detached() to stop, with everything it started.
    Returns False when there is nothing left to signal."""
    if is_windows():
        if proc.poll() is not None:
            # The leader is gone; Windows doesn't stop its children with it, so stop those left.
            left = [k for k in kids or [] if _kid_running(k)]
            for k in left:
                try:
                    k.kill() if hard else k.terminate()
                except Exception:  # noqa: BLE001
                    pass
            return bool(left)
        if hard:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
        else:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
            except (OSError, ValueError):
                subprocess.run(["taskkill", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
        return True
    try:
        os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def kill_tree(proc: subprocess.Popen, grace: float = 10) -> None:
    """Stop a process started with detached() and everything it started: politely first, then by
    force whatever is left after `grace` seconds. Waits for the whole group, not just its leader."""
    kids = _descendants(proc) if is_windows() else None
    for hard, wait_s in ((False, grace), (True, 5)):
        if is_windows():
            kids = list({k.pid: k for k in (kids or []) + _descendants(proc)}.values())
        if not _signal_group(proc, hard, kids):
            break
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            if not _group_alive(proc, kids):
                return
            time.sleep(0.1)
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def terminate_pid(pid: int) -> None:
    """Ask a process (by pid) to stop: SIGTERM, or TerminateProcess on Windows."""
    if is_windows():
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)
        return
    os.kill(pid, signal.SIGTERM)


def exit_signals() -> list[int]:
    """The signals that mean "stop now" on this platform (SIGHUP and SIGQUIT don't exist on Windows)."""
    names = ("SIGTERM", "SIGBREAK") if is_windows() else ("SIGTERM", "SIGHUP", "SIGQUIT")
    return [getattr(signal, n) for n in names if hasattr(signal, n)]


def _psutil():
    try:
        import psutil
    except ImportError:
        return None
    return psutil


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if is_windows():
        ps = _psutil()
        if ps:
            return ps.pid_exists(pid)
        # os.kill(pid, 0) on Windows sends CTRL_C_EVENT, so never use it there.
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], capture_output=True, text=True
        ).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def command_line(pid: int) -> str:
    """A process's command line ("" when it can't be read)."""
    ps = _psutil()
    if ps:
        try:
            return " ".join(ps.Process(pid).cmdline())
        except Exception:  # noqa: BLE001  (gone, or not ours to read)
            return ""
    if is_windows():
        return ""
    try:
        return subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def processes() -> list[tuple[int, int, str, str]] | None:
    """Every process this user can see, [(pid, parent pid, executable name, command line)], from
    psutil; None without it (macOS and Linux use pgrep instead, see heavy.py)."""
    ps = _psutil()
    if not ps:
        return None
    out = []
    for p in ps.process_iter(["pid", "ppid", "name", "cmdline"]):
        info = p.info
        name = (info.get("name") or "").removesuffix(".exe")
        out.append((info["pid"], info.get("ppid") or 0, name, " ".join(info.get("cmdline") or [])))
    return out


# ----------------------------------------------------------------------------- memory


def _meminfo() -> dict[str, int]:
    """Linux: /proc/meminfo in bytes."""
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[0].isdigit():
                out[key] = int(parts[0]) * 1024
    except OSError:
        pass
    return out


def _windows_memory() -> tuple[int, int] | None:
    """(total, available) bytes from GlobalMemoryStatusEx, without psutil."""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
            return int(st.ullTotalPhys), int(st.ullAvailPhys)
    except (AttributeError, OSError, ImportError):
        pass
    return None


def total_memory() -> int:
    if is_macos():
        try:
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
            return int(out.stdout.strip())
        except (OSError, ValueError):
            pass
    elif is_windows():
        win = _windows_memory()
        if win:
            return win[0]
    else:
        info = _meminfo()
        if "MemTotal" in info:
            return info["MemTotal"]
    ps = _psutil()
    return int(ps.virtual_memory().total) if ps else 16 * GB


def free_memory_percent() -> float | None:
    """macOS's own estimate of free memory (what `memory_pressure` prints); elsewhere the
    available share of total memory."""
    if is_macos():
        try:
            out = subprocess.run(["memory_pressure"], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        m = re.search(r"System-wide memory free percentage:\s*(\d+)%", out)
        return float(m.group(1)) if m else None
    total = total_memory()
    avail = _available_elsewhere()
    return round(100 * avail / total, 1) if avail is not None and total else None


def _available_elsewhere() -> int | None:
    if is_windows():
        win = _windows_memory()
        if win:
            return win[1]
    else:
        info = _meminfo()
        if "MemAvailable" in info:
            return info["MemAvailable"]
    ps = _psutil()
    return int(ps.virtual_memory().available) if ps else None


def available_memory() -> int:
    """Bytes a new process can use without pushing the machine into swap."""
    if not is_macos():
        avail = _available_elsewhere()
        return avail if avail is not None else total_memory()
    pct = free_memory_percent()
    if pct is not None:
        return int(total_memory() * pct / 100)
    try:  # macOS without memory_pressure: vm_stat free + inactive + speculative
        out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    except OSError:
        return total_memory()
    m = re.search(r"page size of (\d+)", out)
    page = int(m.group(1)) if m else 4096
    pages = 0
    for key in ("Pages free", "Pages inactive", "Pages speculative"):
        m = re.search(rf"{key}:\s+(\d+)", out)
        if m:
            pages += int(m.group(1))
    return pages * page


def peak_rss_self() -> int:
    """This process's peak resident memory in bytes (0 when the platform can't say)."""
    try:
        import resource
    except ImportError:  # Windows
        ps = _psutil()
        if ps:
            mem = ps.Process().memory_info()
            return int(getattr(mem, "peak_wset", mem.rss))
        return 0
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if is_macos() else rss * 1024  # bytes on macOS, KiB on Linux


# ----------------------------------------------------------------------------- the browser


def open_url(link: str) -> None:
    """Open a link in the default browser (never fails: the link is printed anyway)."""
    with contextlib.suppress(Exception):
        webbrowser.open(link, new=2)
