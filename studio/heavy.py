"""Keeping the machine safe: one heavy step at a time, a memory check before it starts, and
measurements of what each tool actually used.

The design is what keeps memory low (small chunks, steps in sequence, models loaded once).
This module only adds three simple guards, checked once before a heavy step starts, never a
running watchdog:

1. A lock file shared by every studio process on the machine, so two heavy steps never run
   at once, even from two terminals or two agents.
2. No other heavy video process (LivePortrait, Whisper, auto-editor, a stray ffmpeg) is running.
3. Enough memory is free for the step's estimate plus the owner's reserve (8 GB by default).

If 2 or 3 fails, the step waits and says why, then starts when the machine is ready.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from . import config

GB = 1024**3

# Processes that mean another heavy video job is already running on this machine.
HEAVY_PATTERNS = (
    "inference.py",
    "lp_worker",
    "whisper_worker",
    "mlx_whisper",
    "auto-editor",
    "ffmpeg",
    "tesseract",
    "rhubarb",
    "lp_poses",
)
EXECUTABLES = {
    "ffmpeg",
    "tesseract",
    "auto-editor",
    "rhubarb",
}  # by process name (auto-editor: also as a script)
SCRIPTS = {"inference.py", "lp_worker", "lp_poses", "whisper_worker", "mlx_whisper", "auto-editor"}


def total_memory() -> int:
    try:
        out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
        return int(out.stdout.strip())
    except (OSError, ValueError):
        pass
    meminfo = _meminfo()
    return meminfo.get("MemTotal", 16 * GB)


def _meminfo() -> dict[str, int]:
    """Linux fallback (cloud runners): /proc/meminfo in bytes."""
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


def free_memory_percent() -> float | None:
    """macOS's own estimate of free memory (what `memory_pressure` prints)."""
    try:
        out = subprocess.run(["memory_pressure"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"System-wide memory free percentage:\s*(\d+)%", out)
    return float(m.group(1)) if m else None


def available_bytes() -> int:
    pct = free_memory_percent()
    if pct is not None:
        return int(total_memory() * pct / 100)
    meminfo = _meminfo()
    if "MemAvailable" in meminfo:
        return meminfo["MemAvailable"]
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


def _own_family() -> set[int]:
    """This process, its ancestors' chain up to `studio make`, and all its descendants."""
    pids = {os.getpid(), os.getppid()}
    frontier = [os.getpid()]
    while frontier:
        out = subprocess.run(["pgrep", "-P", str(frontier.pop())], capture_output=True, text=True).stdout
        for tok in out.split():
            if tok.isdigit() and int(tok) not in pids:
                pids.add(int(tok))
                frontier.append(int(tok))
    return pids


def other_heavy_processes() -> list[str]:
    """Heavy video processes that aren't ours, including tools a killed step left running.

    Tools are matched by executable name, Python workers by script name in a python command,
    so a shell or editor whose arguments merely mention "ffmpeg" doesn't count.
    """
    mine = _own_family()
    found = []
    for pat in HEAVY_PATTERNS:
        if pat in EXECUTABLES:
            pids = subprocess.run(["pgrep", "-x", pat], capture_output=True, text=True).stdout.split()
            for pid in pids:
                if pid.isdigit() and int(pid) not in mine:
                    found.append(f"{pid} {pat}")
        if pat not in SCRIPTS:
            continue
        out = subprocess.run(["pgrep", "-fl", pat], capture_output=True, text=True).stdout
        for line in out.splitlines():
            pid, _, cmd = line.partition(" ")
            if pid.isdigit() and int(pid) not in mine and is_script_run(cmd, pat):
                found.append(line.strip()[:160])
    return found


def is_script_run(cmd: str, script: str) -> bool:
    """Is `cmd` a Python (any build, e.g. .../Python.app/.../Python) running `script`?"""
    name = re.escape(script.removesuffix(".py"))
    runs = re.search(rf"(^|[\s/]){name}(\.py)?(\s|$)", cmd)
    return bool(runs) and bool(re.search(r"python[0-9.]*(\s|$)", cmd[: runs.start() + 1], re.I))


@contextlib.contextmanager
def heavy_slot(step: str, need_gb: float, wait: bool = True, max_wait_s: float = 3 * 3600) -> Iterator[None]:
    """Hold the machine-wide heavy lock while a heavy step runs."""
    lock_path = config.lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as fh:
        started = time.monotonic()
        announced = False
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait or time.monotonic() - started > max_wait_s:
                    raise SystemExit(f"{step}: another heavy studio step holds {lock_path}") from None
                if not announced:
                    _say(f"{step}: waiting for another heavy studio step to finish")
                    announced = True
                time.sleep(10)
        try:
            _wait_for_room(step, need_gb, wait, started, max_wait_s)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()} {step}\n")
            fh.flush()
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _wait_for_room(step: str, need_gb: float, wait: bool, started: float, max_wait_s: float) -> None:
    last_reason = ""
    while True:
        others = other_heavy_processes()
        avail = available_bytes()
        need = (need_gb + config.RESERVE_GB) * GB
        if others:
            reason = "another heavy video process is running: " + "; ".join(others[:3])
        elif avail < need:
            reason = (
                f"needs {need_gb:.1f} GB plus {config.RESERVE_GB:.0f} GB reserve; {avail / GB:.1f} GB free"
            )
        else:
            return
        if not wait or time.monotonic() - started > max_wait_s:
            raise SystemExit(f"{step}: not starting, {reason}")
        if reason != last_reason:
            _say(f"{step}: waiting, {reason}")
            last_reason = reason
        time.sleep(15)


def _say(msg: str) -> None:
    print(f"[studio] {msg}", file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------- measurement


@dataclass
class Usage:
    """Peak memory and time, summed over the tools a step ran."""

    peak_footprint: int = 0  # bytes, largest single process (includes GPU memory on Apple silicon)
    max_rss: int = 0  # bytes
    tool_seconds: float = 0.0
    tools: list[dict] = field(default_factory=list)

    def add(self, name: str, footprint: int, rss: int, seconds: float) -> None:
        self.peak_footprint = max(self.peak_footprint, footprint)
        self.max_rss = max(self.max_rss, rss)
        self.tool_seconds += seconds
        self.tools.append(
            {
                "tool": name,
                "peak_footprint_mb": footprint // 2**20,
                "max_rss_mb": rss // 2**20,
                "seconds": round(seconds, 1),
            }
        )


USAGE = Usage()

_TIME_RE = {
    "rss": re.compile(r"^\s*(\d+)\s+maximum resident set size", re.M),
    "footprint": re.compile(r"^\s*(\d+)\s+peak memory footprint", re.M),
}


def run(
    cmd: Sequence[str],
    log: Path,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    stdout: Path | None = None,
    feed: Callable[[IO[bytes]], None] | None = None,
) -> None:
    """Run one tool under /usr/bin/time -l, logging its stderr, and record its peak memory.
    With `feed`, the tool reads its input from a pipe that feed(stdin) writes."""
    log.parent.mkdir(parents=True, exist_ok=True)
    timed = [*time_prefix(), *cmd]
    t0 = time.monotonic()
    with open(log, "a") as err:
        err.write(f"\n$ {' '.join(str(c) for c in cmd)}\n")
        err.flush()
        out = open(stdout, "wb") if stdout else err  # progress printed to stdout lands in the log too
        try:
            # Its own process group, so stopping the step stops the tool (and anything it started)
            # instead of leaving it running outside the lock.
            proc = subprocess.Popen(
                timed,
                stderr=err,
                stdout=out,
                stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                env=env,
                cwd=cwd,
                start_new_session=True,
            )
            try:
                if feed and proc.stdin:
                    try:
                        feed(proc.stdin)
                    except BrokenPipeError:
                        pass  # the tool stopped reading: its exit status says why
                    finally:
                        try:
                            proc.stdin.close()
                        except BrokenPipeError:
                            pass
                proc.wait()
            except BaseException:
                kill_group(proc)
                raise
        finally:
            if stdout:
                out.close()
    seconds = time.monotonic() - t0
    tail = _tail(log, 4000)
    rss = _grab(tail, "rss")
    foot = _grab(tail, "footprint") or rss
    USAGE.add(Path(str(cmd[0])).name, foot, rss, seconds)
    if proc.returncode != 0:
        raise SystemExit(f"{Path(str(cmd[0])).name} failed (exit {proc.returncode}); see {log}")


def run_many(
    jobs: Sequence[tuple[Sequence[str], Path]],
    parallel: int,
    on_done: Callable[[int], None] | None = None,
) -> None:
    """Run small single-threaded tools side by side, at most `parallel` at once, each under
    /usr/bin/time -l with its own log; on_done(i) runs as soon as job i succeeds, so its work is
    kept even if a later one fails. If one fails, or the step is stopped, every one still
    running is stopped too (each has its own process group)."""
    pending = list(enumerate(jobs))
    running: dict[subprocess.Popen, tuple[int, Sequence[str], Path, float, IO]] = {}
    try:
        while pending or running:
            while pending and len(running) < max(1, parallel):
                i, (cmd, log) = pending.pop(0)
                log.parent.mkdir(parents=True, exist_ok=True)
                err = open(log, "a")
                err.write(f"\n$ {' '.join(str(c) for c in cmd)}\n")
                err.flush()
                proc = subprocess.Popen(
                    [*time_prefix(), *cmd],
                    stderr=err,
                    stdout=err,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                running[proc] = (i, cmd, log, time.monotonic(), err)
            done = [p for p in running if p.poll() is not None]
            if not done:
                time.sleep(0.05)
                continue
            failed = None
            for proc in done:  # keep every success first, then report a failure
                i, cmd, log, t0, err = running.pop(proc)
                err.close()
                tail = _tail(log, 4000)
                rss = _grab(tail, "rss")
                USAGE.add(Path(str(cmd[0])).name, _grab(tail, "footprint") or rss, rss, time.monotonic() - t0)
                if proc.returncode != 0:
                    failed = failed or f"{Path(str(cmd[0])).name} failed (exit {proc.returncode}); see {log}"
                elif on_done:
                    on_done(i)
            if failed:
                raise SystemExit(failed)
    except BaseException:
        for proc, (_, _, _, _, err) in running.items():
            kill_group(proc)
            err.close()
        raise


def time_prefix() -> list[str]:
    """`/usr/bin/time -l` on macOS (peak memory footprint); nothing elsewhere, where GNU time
    takes different flags. Without it the step still runs; its peak just isn't recorded."""
    if sys.platform == "darwin" and Path("/usr/bin/time").exists():
        return ["/usr/bin/time", "-l"]
    return []


def kill_group(proc: subprocess.Popen, grace: float = 10) -> None:
    """SIGTERM the process group, then SIGKILL whatever is left after `grace` seconds.

    Waits for the whole group, not just its leader: /usr/bin/time exits at once on SIGTERM while
    the tool under it may still be shutting down.
    """
    pgid = proc.pid
    for sig, wait_s in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            break
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.1)
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def exit_on_sigterm() -> None:
    """Turn SIGTERM (and SIGHUP, SIGQUIT) into SystemExit, so `finally` blocks run and a tool's
    group is stopped: tools run in their own session, so a closed terminal doesn't reach them."""

    def handler(signum, frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, handler)


def _tail(path: Path, n: int) -> str:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - n))
        return fh.read().decode("utf-8", "replace")


def _grab(text: str, key: str) -> int:
    hits = _TIME_RE[key].findall(text)
    return int(hits[-1]) if hits else 0
