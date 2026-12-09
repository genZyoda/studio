"""`studio review`: serve the privacy report on 127.0.0.1 so its buttons save decisions to disk.

Only this machine can reach it. Every request needs the random token from the URL it prints
(after the first page load it travels as a SameSite=Strict cookie), and a Host other than this
server's own address is refused, so another web page can't read the recording or the crops of
private text through DNS rebinding.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .workdir import Work, read_json, write_json


def serve(w: Work, port: int = 0, open_browser: bool = True) -> None:
    token = secrets.token_urlsafe(16)
    root = (w / "privacy").resolve()
    screen = Path(w.source["screen"])
    decisions_path = root / "decisions.json"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _ok_host(self) -> bool:
            port = self.server.server_address[1]
            return self.headers.get("host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _query_token(self) -> str:
            return parse_qs(urlparse(self.path).query).get("token", [""])[0]

        def _cookie_token(self) -> str:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("cookie", ""))
            except CookieError:
                return ""
            name = f"studio_review_{self.server.server_address[1]}"  # cookies ignore ports
            return jar[name].value if name in jar else ""

        def _ok_token(self) -> bool:
            return any(
                secrets.compare_digest(t, token) for t in (self._query_token(), self._cookie_token()) if t
            )

        def _allowed(self) -> bool:
            if self._ok_host() and self._ok_token():
                return True
            self.send_error(HTTPStatus.FORBIDDEN)
            return False

        def do_GET(self):  # noqa: N802
            if not self._allowed():
                return None
            path = urlparse(self.path).path
            if path in ("/", "/report.html"):
                return self._file(root / "report.html", "text/html; charset=utf-8", set_cookie=True)
            if path == "/api/decisions":
                data = read_json(decisions_path, {"version": 1, "flags": {}})
                return self._bytes(json.dumps(data).encode(), "application/json")
            if path == "/media/screen":
                return self._file(screen, "video/mp4", ranged=True)
            m = re.fullmatch(r"/(thumbs|frames)/([A-Za-z0-9._-]+\.jpg)", path)
            if m:
                return self._file(root / m.group(1) / m.group(2), "image/jpeg")
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):  # noqa: N802
            if not self._allowed():
                return None
            if urlparse(self.path).path != "/api/decisions":
                return self.send_error(HTTPStatus.NOT_FOUND)
            try:
                n = int(self.headers.get("content-length", ""))
            except ValueError:
                return self.send_error(HTTPStatus.LENGTH_REQUIRED)
            if n < 0:
                return self.send_error(HTTPStatus.BAD_REQUEST)
            if n > 2_000_000:
                return self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            try:
                body = json.loads(self.rfile.read(n))
                flags = {str(k): v for k, v in body.get("flags", {}).items() if v in ("blur", "keep")}
            except (ValueError, AttributeError):
                return self.send_error(HTTPStatus.BAD_REQUEST)
            write_json(decisions_path, {"version": 1, "flags": flags})
            self._bytes(b'{"ok":true}', "application/json")

        def _bytes(self, data: bytes, ctype: str):
            self.send_response(HTTPStatus.OK)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _file(self, p: Path, ctype: str, ranged: bool = False, set_cookie: bool = False):
            if not p.exists():
                return self.send_error(HTTPStatus.NOT_FOUND)
            size = p.stat().st_size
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
                port = self.server.server_address[1]
                self.send_header(
                    "set-cookie", f"studio_review_{port}={token}; Path=/; HttpOnly; SameSite=Strict"
                )
            self.send_header("cache-control", "no-store")
            length = end - start + 1
            self.send_header("content-type", ctype)
            self.send_header("accept-ranges", "bytes")
            self.send_header("content-length", str(length))
            self.end_headers()
            with open(p, "rb") as fh:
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

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?token={token}"
    print(
        f"Privacy review for {w.name}: {url}\nChoices save to {decisions_path}. Ctrl-C to stop.", flush=True
    )
    if open_browser and os.environ.get("STUDIO_NO_BROWSER") != "1":
        subprocess.run(["open", url], check=False)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
