"""Decisions render by themselves, in the background, without touching what the owner is watching.

The review server starts `studio make` once decisions saved on the page are out of the video and
the owner has stopped deciding for a moment (DEBOUNCE_S). Nothing on the page changes while it
runs except a quiet banner: the render writes a .part file and swaps it in at the end, the open
page keeps streaming the version it loaded (review.py pins it by file descriptor), and the new
version is loaded only when the owner presses for it, at the same moment in the video.

One make per work folder at a time, whoever starts it (this server, an agent, a terminal):
`make_lock` is an flock held for the whole make, so `running()` also sees an agent's make.
Decisions saved during a render start another one when it ends. Output goes to review/make.log
(owner-only). STUDIO_NO_AUTO_MAKE=1 turns it off (tests set it).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator

from .workdir import Work

DEBOUNCE_S = 20.0


def enabled() -> bool:
    return os.environ.get("STUDIO_NO_AUTO_MAKE") != "1"


def _lock_path(w: Work):
    p = w / ".studio" / "make.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextlib.contextmanager
def make_lock(w: Work, say: Callable[[str], None] = lambda s: None) -> Iterator[None]:
    """Held for a whole `studio make` of this folder; a second make waits for the first."""
    fd = os.open(_lock_path(w), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("[studio] make: another make of this folder is running; waiting for it")
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def running(w: Work) -> bool:
    """Is a make of this folder running right now (from anywhere)?"""
    try:
        fd = os.open(_lock_path(w), os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _log(w: Work, line: str) -> None:
    p = w / "review" / "make.log"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
    except OSError:
        pass


class Renderer:
    """Debounced background make for one work folder: poke() after decisions are saved."""

    def __init__(
        self,
        w: Work,
        stale: Callable[[], list[str]],
        delay: float | None = None,
        argv: list[str] | None = None,
    ) -> None:
        self.w = w
        self.stale = stale
        self.delay = DEBOUNCE_S if delay is None else delay
        self.argv = argv or [sys.executable, "-m", "studio", "make", str(w.path)]
        self._timer: threading.Timer | None = None
        self._proc: subprocess.Popen | None = None
        self._again = False
        self._lock = threading.Lock()

    def poke(self) -> None:
        if not enabled():
            return
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._again = True  # decided during a render: render again when it ends
                return
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self.delay, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def pending(self) -> bool:
        """A render is waiting to start or running (here or anywhere)."""
        with self._lock:
            mine = bool(self._timer and self._timer.is_alive()) or bool(
                self._proc and self._proc.poll() is None
            )
        return mine or running(self.w)

    def _fire(self) -> None:
        try:
            if not self.stale():
                return
            self._start()
        except Exception as e:  # noqa: BLE001  (never take the review server down)
            _log(self.w, f"background render failed to start: {type(e).__name__}: {e}")

    def _start(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._again = True
                return
            self._again = False
            _log(self.w, "rendering the latest decisions in the background")
            fd = os.open(self.w / "review" / "make.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as fh:
                env = {
                    **os.environ,
                    "STUDIO_FROM_REVIEW": "1",
                    "STUDIO_MAKE_REASON": "your decisions on the review page",
                }
                self._proc = subprocess.Popen(
                    self.argv,
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    cwd=str(self.w.path),
                    env=env,
                    start_new_session=True,
                    close_fds=True,
                )
            proc = self._proc

        def watch() -> None:
            code = proc.wait()
            _log(self.w, f"background render finished ({code})")
            with self._lock:
                again = self._again
            if again:
                self.poke()

        threading.Thread(target=watch, daemon=True).start()

    def cancel(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
