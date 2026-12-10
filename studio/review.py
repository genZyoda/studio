"""`studio review`: serve the review page on 127.0.0.1 so its buttons save decisions to disk.

Only this machine can reach it. Every request needs the random token from the URL it prints
(after the first page load it travels as a SameSite=Strict cookie), and a Host other than this
server's own address is refused, so another web page can't read the recording, the video or the
crops of private text through DNS rebinding. A POST from another origin is refused too. The page
is built fresh on every load (its inline script carries a per-load nonce, and the Content Security
Policy allows nothing from outside this server), and choices save to review/decisions.json.

Review mode (studio.autoreview) runs this same server in the background: it registers itself in
review/server.json, the open page polls /api/version to offer a new render (never reloading by itself), "Tell Claude"
messages POST to /api/request (review/requests.json), and `studio review --stop` POSTs to
/api/shutdown. Without a page open for idle_s seconds, it stops by itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import signal
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import (
    auto_make,
    autoreview,
    comment_hook,
    config,
    decisions,
    history,
    owner_requests,
    platforms,
    projects,
    taste,
)
from .workdir import Work

# Files the page may load, by folder in the work folder (names only: no "/" or leading dot).
FILE_ROUTE = re.compile(
    r"/f/(clips|clips/dropped|thumbs|privacy/thumbs|privacy/frames|kit|review/stills)/([A-Za-z0-9][A-Za-z0-9._-]*\.(mp4|jpg|jpeg|png))"
)
TYPES = {"mp4": "video/mp4", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}
MAX_BODY = 2_000_000


def csp(nonce: str) -> str:
    return (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        "style-src 'unsafe-inline'; "
        "img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


# A page that polled this recently is open and will reload by itself. Generous, because browsers
# slow the timers of a hidden tab to about once a minute.
WATCHING_S = 150.0
PINNED_VERSIONS = 3  # video versions an open page may still be streaming


def page_token(w: Work) -> str:
    """This work folder's page token, kept in review/token (owner-only) so the link stays the same
    across restarts and can be bookmarked. A new one is made if it's missing or malformed."""
    p = w / "review" / "token"
    try:
        t = p.read_text().strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", t):
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(16)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(t + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return t


def serve(
    w: Work, port: int = 0, open_browser: bool = True, idle_s: float | None = None, register: bool = True
) -> None:
    """Serve until Ctrl-C, `studio review --stop`, or idle_s seconds with no request at all."""
    token = page_token(w)
    cookie_name = "studio_review_" + hashlib.sha256(token.encode()).hexdigest()[:12]
    hook = comment_hook.Dispatcher(w)
    keep = taste.Syncer(w)  # the owner's taste dataset, when taste_db is set

    def stale_steps() -> list[str]:
        from .review_page import _step_states

        return _step_states(w)

    renders = auto_make.Renderer(w, stale_steps)  # decisions render by themselves, in the background
    pins: dict[str, int] = {}  # video version -> an open fd, so an open page keeps its version
    pins_lock = threading.Lock()
    priv = (w / "privacy").resolve()
    screen = Path(w.source["screen"])
    seen = {"any": time.time(), "poll": 0.0}

    def video_file() -> Path:
        done = w.done_file("render")
        if done.exists():
            outs = json.loads(done.read_text()).get("outputs") or []
            if outs:
                return w / outs[0]
        return w / "out" / ((w.plan.get("output") or {}).get("file", "video.mp4"))

    def rev() -> str:
        """Changes whenever a render writes a new video. A render writes the video and then its done
        file, so the done file alone marks a finished render (one change, one reload); the video
        counts only when there is no done file."""
        done = w.done_file("render")
        for p in (done, video_file()) if not done.exists() else (done,):
            try:
                st = p.stat()
                return f"{st.st_size}.{st.st_mtime_ns}"
            except OSError:
                continue
        return "-"

    def pin_video() -> str | None:
        """Open the current video and keep it open under its version id. A render swaps a new
        file in (rename), but this fd still reads the version the page loaded, so a page that is
        playing never streams half of one render and half of the next."""
        p = video_file()
        try:
            fd = platforms.open_read(p)
        except OSError:
            return None
        st = os.fstat(fd)
        vid = f"{st.st_ino}.{st.st_mtime_ns}"
        with pins_lock:
            if vid in pins:
                os.close(fd)
            else:
                pins[vid] = fd
                while len(pins) > PINNED_VERSIONS:  # oldest first (dicts keep insertion order)
                    os.close(pins.pop(next(iter(pins))))
        return vid

    def reqs_rev() -> str:
        try:
            st = owner_requests.path(w).stat()
            return f"{st.st_size}.{st.st_mtime_ns}"
        except OSError:
            return "-"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _port(self) -> int:
            return self.server.server_address[1]

        def _hosts(self) -> tuple[str, str]:
            return (f"127.0.0.1:{self._port()}", f"localhost:{self._port()}")

        def _ok_host(self) -> bool:
            return self.headers.get("host", "") in self._hosts()

        def _query_token(self) -> str:
            return parse_qs(urlparse(self.path).query).get("token", [""])[0]

        def _cookie_token(self) -> str:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("cookie", ""))
            except CookieError:
                return ""
            name = cookie_name  # cookies ignore ports, and one port serves many work folders over time
            return jar[name].value if name in jar else ""

        def _ok_token(self) -> bool:
            # A token in the URL must be this folder's own: an old tab for another video carries
            # its own token, and must not ride on this folder's cookie.
            q = self._query_token()
            t = q or self._cookie_token()
            return bool(t) and secrets.compare_digest(t, token)

        def _allowed(self) -> bool:
            if self._ok_host() and self._ok_token():
                seen["any"] = time.time()
                return True
            self.send_error(HTTPStatus.FORBIDDEN)
            return False

        def do_GET(self):  # noqa: N802
            if not self._allowed():
                return None
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._page()
            if path == "/report.html":  # the privacy report on its own, as before
                return self._file(priv / "report.html", "text/html; charset=utf-8", set_cookie=True)
            if path == "/api/state":
                return self._json(self._state())
            if path == "/api/version":  # the open page polls this to reload after a new render
                watching = time.time() - seen["poll"] < WATCHING_S
                if "probe=1" not in (urlparse(self.path).query or ""):
                    seen["poll"] = time.time()
                return self._json(
                    {
                        "pid": os.getpid(),
                        "rev": rev(),
                        "watching": watching,
                        "reqs": reqs_rev(),
                        "rendering": renders.pending(),
                    }
                )
            if path == "/api/project":  # every video in this project, its versions, what's being made
                return self._json(history.project(w))
            if path == "/media/history":  # an earlier version of one of this project's videos
                q = parse_qs(urlparse(self.path).query)
                vid, n = q.get("video", [""])[0], q.get("v", [""])[0]
                f = (
                    history.version_file(w, vid, int(n), vertical=q.get("shape", [""])[0] == "9x16")
                    if n.isdigit()
                    else None
                )
                if not f:
                    return self.send_error(HTTPStatus.NOT_FOUND)
                return self._file(f, "video/mp4", ranged=True)
            if path == "/history-poster":  # a version's poster frame, here or in another project
                q = parse_qs(urlparse(self.path).query)
                f = projects.poster(w, q.get("p", [w.name])[0], q.get("video", [""])[0], q.get("v", [""])[0])
                if not f:
                    return self.send_error(HTTPStatus.NOT_FOUND)
                return self._file(f, "image/jpeg")
            if path == "/projects":  # every project in the studio folder, live
                return self._projects_page()
            if path == "/api/projects":
                return self._json({"projects": projects.listing(w)})
            if path == "/api/requests":  # comments and their status (the page polls it)
                return self._json({"requests": owner_requests.load(w)})
            if path == "/api/decisions":  # the privacy report's own API
                return self._json({"version": 1, "flags": decisions.load(w).get("privacy") or {}})
            if path == "/media/screen":
                return self._file(screen, "video/mp4", ranged=True)
            if path == "/media/video":
                vid = parse_qs(urlparse(self.path).query).get("v", [""])[0]
                with pins_lock:
                    fd = pins.get(vid)
                    if fd is not None:
                        fd = os.dup(fd)  # this request's own copy: a pin closed meanwhile can't pull it away
                if fd is not None:
                    return self._file(video_file(), "video/mp4", ranged=True, fd=fd)
                return self._file(video_file(), "video/mp4", ranged=True)
            m = FILE_ROUTE.fullmatch(unquote(path))
            if m and ".." not in m.group(2):
                return self._file(w / m.group(1) / m.group(2), TYPES[m.group(3)], ranged=m.group(3) == "mp4")
            m = re.fullmatch(
                r"/(thumbs|frames)/([A-Za-z0-9][A-Za-z0-9._-]*\.jpg)", path
            )  # report.html's paths
            if m:
                return self._file(priv / m.group(1) / m.group(2), "image/jpeg")
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):  # noqa: N802
            if not self._allowed():
                return None
            origin = self.headers.get("origin")
            if origin is not None and origin not in tuple(f"http://{h}" for h in self._hosts()):
                return self.send_error(HTTPStatus.FORBIDDEN)
            path = urlparse(self.path).path
            if path not in (
                "/api/state",
                "/api/decisions",
                "/api/request",
                "/api/request/remove",
                "/api/shutdown",
                "/api/projects/open",
            ):
                return self.send_error(HTTPStatus.NOT_FOUND)
            try:
                n = int(self.headers.get("content-length", ""))
            except ValueError:
                return self.send_error(HTTPStatus.LENGTH_REQUIRED)
            if n < 0:
                return self.send_error(HTTPStatus.BAD_REQUEST)
            if n > MAX_BODY:
                return self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            try:
                body = json.loads(self.rfile.read(n))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.send_error(HTTPStatus.BAD_REQUEST)
            if path == "/api/shutdown":  # `studio review --stop`
                self._json({"ok": True})
                threading.Thread(target=httpd.shutdown, daemon=True).start()
                return None
            if path == "/api/projects/open":  # open another project's review page (its own server)
                link = projects.open_link(w, body.get("name"))
                if not link:
                    return self.send_error(HTTPStatus.NOT_FOUND)
                return self._json({"ok": True, "url": link})
            if path == "/api/request":  # "Tell Claude what to change"
                saved = owner_requests.add(w, body)
                if not saved:
                    return self.send_error(HTTPStatus.BAD_REQUEST)
                hook.poke()  # the owner's comment command runs once they stop typing
                keep.poke()
                return self._json({"ok": True, "request": saved, "requests": owner_requests.load(w)})
            if path == "/api/request/remove":  # take back a comment nobody picked up yet
                rid = body.get("id")
                if not isinstance(rid, str) or not owner_requests.remove(w, [rid], only_new=True):
                    return self.send_error(HTTPStatus.BAD_REQUEST)
                keep.poke()
                return self._json({"ok": True, "requests": owner_requests.load(w)})
            if path == "/api/decisions":  # privacy choices only (the standalone report)
                flags = body.get("flags")
                if not isinstance(flags, dict):
                    return self.send_error(HTTPStatus.BAD_REQUEST)
                doc = decisions.load(w)
                doc["privacy"] = {**(doc.get("privacy") or {}), **flags}
                decisions.save(w, doc)
                keep.poke()
                renders.poke()
                return self._json({"ok": True})
            decisions.save(w, body)
            keep.poke()
            renders.poke()
            self._json({"ok": True, **self._state()})

        def _state(self) -> dict:
            from .review_page import _step_states

            return {
                "decisions": decisions.load(w),
                "stale": _step_states(w),
                "rendering": renders.pending(),
                "auto_render": auto_make.enabled(),
                "active_plan": w.plan_name,
                "rendered_plan": decisions.rendered_plan(w),
                "requests": owner_requests.load(w),
            }

        def _page(self):
            seen["poll"] = time.time()  # a page just opened counts as watched before its first poll
            from . import stills
            from .review_page import build, page_html

            nonce = secrets.token_urlsafe(16)
            m = build(w)
            m["rev"] = rev()  # the page's starting point, so a render landing before its first poll counts
            m["video_pin"] = pin_video()
            m["rendering"] = renders.pending()
            m["auto_render"] = auto_make.enabled()
            stills.attach(w, m, make=True)
            data = page_html(m, nonce=nonce).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("set-cookie", f"{cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("content-security-policy", csp(nonce))
            self._common("text/html; charset=utf-8", len(data))
            self.end_headers()
            self.wfile.write(data)

        def _projects_page(self):
            nonce = secrets.token_urlsafe(16)
            data = projects.page_html(projects.listing(w), nonce=nonce, here=w.name).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("set-cookie", f"{cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("content-security-policy", csp(nonce))
            self._common("text/html; charset=utf-8", len(data))
            self.end_headers()
            self.wfile.write(data)

        def _common(self, ctype: str, length: int) -> None:
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(length))
            self.send_header("cache-control", "no-store")
            self.send_header("x-content-type-options", "nosniff")
            self.send_header("referrer-policy", "no-referrer")
            self.send_header("x-frame-options", "DENY")

        def _json(self, obj) -> None:
            data = json.dumps(obj).encode()
            self.send_response(HTTPStatus.OK)
            self._common("application/json", len(data))
            self.end_headers()
            self.wfile.write(data)

        def _file(
            self, p: Path, ctype: str, ranged: bool = False, set_cookie: bool = False, fd: int | None = None
        ):
            if fd is None:
                if not p.is_file():
                    return self.send_error(HTTPStatus.NOT_FOUND)
                try:
                    fd = platforms.open_read(p)
                except OSError:
                    return self.send_error(HTTPStatus.NOT_FOUND)
            with os.fdopen(fd, "rb") as fh:
                return self._send(fh, ctype, ranged, set_cookie)

        def _send(self, fh, ctype: str, ranged: bool, set_cookie: bool):
            size = os.fstat(fh.fileno()).st_size
            start, end = 0, size - 1
            rng = self.headers.get("range") if ranged else None
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
                else:
                    start = max(0, size - int(m.group(2)))
                if size == 0 or start >= size or end < start:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("content-range", f"bytes */{size}")
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return None
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("content-range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            if set_cookie:
                self.send_header("set-cookie", f"{cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict")
            length = end - start + 1
            self._common(ctype, length)
            self.send_header("accept-ranges", "bytes")
            self.end_headers()
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    want = port or (config.user_settings_quiet().review_port or 0)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", want), Handler)
    except OSError:
        if port:
            raise
        httpd = None
        # The bookmark follows the video being reviewed now: another folder's review server
        # holding it is stopped, unless its page is open (then this page gets a free port).
        older = autoreview.holder(config.studio_root(), want, w) if want else None
        if older is not None:
            info = autoreview.live(older) or {}
            # Only a server that answered, and said no page is open, gives the port up; a busy
            # one (no answer) or one whose page is open keeps it.
            if "rev" not in info or info.get("watching", True):
                older = None
        if older is not None and autoreview.stop(older):
            for _ in range(20):
                try:
                    httpd = ThreadingHTTPServer(("127.0.0.1", want), Handler)
                    break
                except OSError:
                    time.sleep(0.1)
        if httpd is None:
            print(f"[studio] review: port {want} is taken, so this page gets another", flush=True)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    if owner_requests.undispatched(w):  # comments saved while no command could run
        hook.poke()
    keep.poke()  # catch the dataset up with anything saved while no server ran
    renders.poke()  # decisions saved while no server ran (or by an agent) render too
    history.adopt(w, background=True)  # a project made before history: what it holds now is v1
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?token={token}"
    if register:
        autoreview.write_registry(w, httpd.server_address[1], token)
    print(
        f"Review page for {w.name}: {url}\nChoices save to {decisions.path(w)}. "
        "Ctrl-C or `studio review --stop` to stop.",
        flush=True,
    )
    stopping = threading.Event()

    def stop(*_a) -> None:
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=httpd.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
    if idle_s:

        def watchdog() -> None:
            while not stopping.wait(min(60.0, idle_s / 4)):
                if time.time() - seen["any"] > idle_s:
                    print(f"[studio] review: no page open for {idle_s / 3600:.1f} h, stopping", flush=True)
                    stop()

        threading.Thread(target=watchdog, daemon=True).start()
    if open_browser:  # in the background: a slow browser launch mustn't hold up serving
        threading.Thread(target=autoreview.open_browser, args=(url,), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        hook.cancel()
        renders.cancel()
        keep.cancel()
        httpd.server_close()
        if register:
            autoreview.clear_registry(w)
