"""Review mode without typing a command: `studio make` opens the review page by itself.

With `auto_review = true` in the owner's studio config (~/.config/studio/config.toml, or the file
STUDIO_CONFIG names), a finished make starts `studio review` in the background, detached from the
terminal, and it opens the browser on the page. Off by default.

One review server per work folder. A running one is recorded in review/server.json (its pid,
port and token; 0600, since the token opens the page). Starting review mode again reuses it: the
open page notices the new render and reloads, and the browser is opened again only if no page is
watching. The server stops on `studio review --stop`, or by itself after IDLE_HOURS with no page
open.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .workdir import Work

IDLE_HOURS = 4.0


def idle_seconds() -> float | None:
    """How long a background review server waits with no page open: STUDIO_REVIEW_IDLE_HOURS, else
    review_idle_hours in the owner's config, else IDLE_HOURS. None (0 hours in the config): it stays
    up, so a bookmarked link keeps working."""
    env = os.environ.get("STUDIO_REVIEW_IDLE_HOURS")
    if env is None:
        conf = config.user_settings_quiet().review_idle_hours
        if conf is not None:
            return None if conf == 0 else max(60.0, conf * 3600)
    try:
        h = float(env if env is not None else IDLE_HOURS)
    except ValueError:
        h = IDLE_HOURS
    if not math.isfinite(h) or h <= 0:
        h = IDLE_HOURS
    return max(60.0, h * 3600)


def enabled() -> bool:
    """auto_review from the owner's config. A broken file never breaks a make: it reads as off."""
    env = os.environ.get("STUDIO_AUTO_REVIEW")
    if env in ("0", "1"):
        return env == "1"
    import tomllib

    p = config.user_config_file()
    try:
        doc = tomllib.loads(p.read_text())
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        print(f"[studio] {p}: can't read it, so review mode stays off ({e})", file=sys.stderr)
        return False
    v = doc.get("auto_review", False)
    if not isinstance(v, bool):
        print(f"[studio] {p}: auto_review must be true or false", file=sys.stderr)
        return False
    return v


# ----------------------------------------------------------------------------- the registry


def registry(w: Work) -> Path:
    return w / "review" / "server.json"


def write_registry(w: Work, port: int, token: str) -> None:
    p = registry(w)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"pid": os.getpid(), "port": port, "token": token, "started": time.time()}, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def clear_registry(w: Work) -> None:
    """Remove review/server.json if it is this process's."""
    try:
        if json.loads(registry(w).read_text()).get("pid") == os.getpid():
            registry(w).unlink(missing_ok=True)
    except (OSError, ValueError, AttributeError):
        pass


def url(info: dict) -> str:
    return f"http://127.0.0.1:{info['port']}/?token={info['token']}"


def _probe(info: dict) -> tuple[str, dict | None]:
    """("ok", version) | ("gone", None): nothing of ours on that port | ("unsure", None): it didn't answer in time."""
    try:
        c = http.client.HTTPConnection("127.0.0.1", int(info["port"]), timeout=3.0)
        c.request(
            "GET",
            f"/api/version?probe=1&token={info['token']}",
            headers={"Host": f"127.0.0.1:{info['port']}"},
        )
        r = c.getresponse()
        body = r.read()
        if r.status != 200:
            return "gone", None
        v = json.loads(body)
        return ("ok", v) if isinstance(v, dict) and v.get("pid") == info["pid"] else ("gone", None)
    except ConnectionRefusedError:
        return "gone", None
    except (TimeoutError, OSError, http.client.HTTPException):
        return "unsure", None
    except ValueError:
        return "gone", None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_review_server(pid: int) -> bool:
    """The pid is alive and is a `studio review` process (not a stranger that got a dead server's pid)."""
    if not _pid_alive(pid):
        return False
    try:
        cmd = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "studio" in cmd and " review " in f" {cmd} "


def _call(info: dict, method: str, path: str, timeout: float = 3.0) -> dict | None:
    try:
        c = http.client.HTTPConnection("127.0.0.1", int(info["port"]), timeout=timeout)
        sep = "&" if "?" in path else "?"
        c.request(
            method,
            f"{path}{sep}token={info['token']}",
            body=b"{}" if method == "POST" else None,
            headers={"Host": f"127.0.0.1:{info['port']}", "content-length": "2"}
            if method == "POST"
            else {"Host": f"127.0.0.1:{info['port']}"},
        )
        r = c.getresponse()
        body = r.read()
        return json.loads(body) if r.status == 200 else None
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return None


def live(w: Work) -> dict | None:
    """The review server running for this work folder (its registry plus /api/version), or None.
    A registry whose server is gone is removed."""
    p = registry(w)
    try:
        info = json.loads(p.read_text())
        int(info["port"]), str(info["token"]), int(info["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    status, v = _probe(info)
    if status == "ok" and v:
        return {**info, **v}
    if status == "unsure" and _is_review_server(int(info["pid"])):
        return {**info, "watching": False}  # busy, not gone: never start a second one beside it
    p.unlink(missing_ok=True)
    return None


def open_browser(link: str) -> None:
    if os.environ.get("STUDIO_NO_BROWSER") == "1":
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.run([opener, link], check=False, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        pass


def start(w: Work, wait: float = 20.0, open_page: bool = True, quiet: bool = False) -> dict | None:
    """Review mode for this work folder: reuse its server or start one in the background."""
    info = live(w)
    if info and (quiet or not open_page):
        return info
    if info:
        if info.get("watching"):
            print(f"Review mode: the open page offers this render when it's ready ({url(info)})")
        else:
            print(f"Review mode: opening {url(info)}")
            open_browser(url(info))
        return info
    log = w / "review" / "server.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)  # it holds the page's token
    os.chmod(log, 0o600)
    with os.fdopen(fd, "ab") as fh:
        subprocess.Popen(
            [sys.executable, "-m", "studio", "review", str(w.path), "--background"]
            + ([] if open_page else ["--no-open"]),
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # detached: closing the terminal doesn't stop it
            close_fds=True,
            env=os.environ.copy(),
        )
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.25)
        info = live(w)
        if info:
            if not quiet:
                print(
                    f"Review mode is open in your browser: {url(info)}\n(stop it with: studio review --stop)"
                )
            return info
    print(f"[studio] review mode didn't start; see {log}", file=sys.stderr)
    return None


def stop(w: Work) -> bool:
    info = live(w)
    if not info:
        return False
    _call(info, "POST", "/api/shutdown")
    for _ in range(40):
        if not registry(w).exists():
            break
        time.sleep(0.1)
    else:  # it didn't answer: the registry's own pid gets SIGTERM, which the server handles
        try:
            if json.loads(registry(w).read_text()).get("pid") == info["pid"] and _is_review_server(
                int(info["pid"])
            ):
                os.kill(int(info["pid"]), signal.SIGTERM)
        except (OSError, ValueError):
            pass
    registry(w).unlink(missing_ok=True)
    return True


def holder(root: Path, port: int, mine: Work) -> Work | None:
    """Another work folder whose review server holds this port, if any."""
    try:
        folders = [p for p in root.iterdir() if (p / "review" / "server.json").exists()]
    except OSError:
        return None
    for p in folders:
        w = Work(p)
        if w.path.resolve() == mine.path.resolve():
            continue
        try:
            if int(json.loads(registry(w).read_text()).get("port", -1)) == port and live(w):
                return w
        except (OSError, ValueError, TypeError):
            continue
    return None


def latest(root: Path) -> Work | None:
    """The work folder used most recently (its last render, decision or comment)."""
    best, when = None, -1.0
    for src in root.glob("*/source.json"):
        w = Work(src.parent)
        t = 0.0
        for p in (
            w / "review" / "requests.json",
            w / "review" / "decisions.json",
            w / "review" / "rendered.json",
            w / ".studio" / "done" / "render.json",
            src,
        ):
            try:
                t = max(t, p.stat().st_mtime)
            except OSError:
                continue
        if t > when:
            best, when = w, t
    return best


def stop_all(root: Path) -> list[Path]:
    stopped = []
    for reg in sorted(root.glob("*/review/server.json")):
        w = Work(reg.parent.parent)
        if stop(w):
            stopped.append(w.path)
    return stopped
