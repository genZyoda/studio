"""Comments reach an agent by themselves: the review server runs the owner's own command.

With `review_on_comment = ["<command>", "<arg>", ...]` in the owner's studio config, the review
server runs that command once new comments have been saved and the owner has stopped typing for
a moment (DEBOUNCE_S, so five comments in a row start one agent session, not five). The command
gets the work folder and the comments' ids in its environment:

    STUDIO_WORKDIR       the work folder
    STUDIO_REQUEST_IDS   the new comments' ids, space-separated
    STUDIO_REQUEST_COUNT how many

and nothing else from the page (never its token). What the command does is the owner's business:
start an agent session in their own app, send a notification, anything. studio itself never
contacts anything. Each comment is handed to the command once (dispatched_at in
review/requests.json); a command that couldn't start, or exits with an error, hands them back, so
the next comment (or the next server start) tries again; so does one nobody picked up within 15
minutes of being handed over. Output goes to review/hook.log (owner-only).
"""

from __future__ import annotations

import os
import subprocess
import threading
import time

from . import config, owner_requests, platforms
from .workdir import Work

DEBOUNCE_S = 45.0
WAIT_S = 600.0  # how long to wait for the command's exit status


def debounce_seconds() -> float:
    try:
        v = float(os.environ.get("STUDIO_COMMENT_DEBOUNCE_S", DEBOUNCE_S))
    except ValueError:
        return DEBOUNCE_S
    return min(max(v, 0.0), 3600.0) if v == v else DEBOUNCE_S


def command() -> tuple[str, ...] | None:
    if os.environ.get("STUDIO_NO_COMMENT_HOOK") == "1":
        return None
    return config.user_settings_quiet().review_on_comment


_DISPATCHING = threading.Lock()  # two timers firing at once must not hand the same comments over twice


def _log(w: Work, line: str) -> None:
    p = w / "review" / "hook.log"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
    except OSError:
        pass  # a log we can't write never stops a comment from being handed over


def dispatch(w: Work) -> list[str]:
    """Run the owner's command for the comments not handed over yet. Returns their ids."""
    with _DISPATCHING:
        return _dispatch(w)


def _dispatch(w: Work) -> list[str]:
    cmd = command()
    if not cmd:
        return []
    new = owner_requests.undispatched(w)
    if not new:
        return []
    ids = [r["id"] for r in new]
    env = {
        **os.environ,
        "STUDIO_WORKDIR": str(w.path),
        "STUDIO_REQUEST_IDS": " ".join(ids),
        "STUDIO_REQUEST_COUNT": str(len(ids)),
    }
    log = w / "review" / "hook.log"
    try:
        _log(w, f"running the comment command for {len(ids)} comment(s): {' '.join(ids)}")
        try:
            fh = os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab")
        except OSError:
            fh = None  # no log: the command still runs, its output goes nowhere
        with fh or open(os.devnull, "ab") as out:
            proc = subprocess.Popen(
                list(cmd),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                cwd=str(w.path),
                env=env,
                close_fds=True,
                **platforms.background(),
            )
    except OSError as e:
        _log(w, f"the comment command didn't start: {e}")
        return []
    owner_requests.mark_dispatched(w, ids)

    def watch() -> None:  # a command that fails hands the comments back, to try again later
        try:
            code = proc.wait(timeout=WAIT_S)
        except subprocess.TimeoutExpired:
            proc.wait()  # still running: it started, which is all that's asked; reap it when it ends
            return
        if code != 0:
            owner_requests.clear_dispatched(w, ids)
            _log(w, f"the comment command exited with {code}; those comments will be handed over again")

    threading.Thread(target=watch, daemon=True).start()
    return ids


class Dispatcher:
    """Debounced dispatch for one work folder: poke() on every new comment."""

    def __init__(self, w: Work, delay: float | None = None) -> None:
        self.w = w
        self.delay = debounce_seconds() if delay is None else delay
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def poke(self) -> None:
        if not command():
            return
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self.delay, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        try:
            dispatch(self.w)
        except Exception as e:  # noqa: BLE001  (never take the review server down)
            _log(self.w, f"comment command failed: {type(e).__name__}: {e}")

    def cancel(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
