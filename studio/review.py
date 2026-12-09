"""`studio review`: serve the privacy report on 127.0.0.1 so its buttons save decisions to disk.

Only this machine can reach it, and saving needs the random token in the URL it prints.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from http import HTTPStatus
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

        def _ok_token(self) -> bool:
            q = parse_qs(urlparse(self.path).query)
            return secrets.compare_digest(q.get("token", [""])[0], token)

        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/report.html"):
                return self._file(root / "report.html", "text/html; charset=utf-8")
            if path == "/api/decisions":
                if not self._ok_token():
                    return self.send_error(HTTPStatus.FORBIDDEN)
                data = read_json(decisions_path, {"version": 1, "flags": {}})
                return self._bytes(json.dumps(data).encode(), "application/json")
            if path == "/media/screen":
                return self._file(screen, "video/mp4", ranged=True)
            m = re.fullmatch(r"/(thumbs|frames)/([A-Za-z0-9._-]+\.jpg)", path)
            if m:
                return self._file(root / m.group(1) / m.group(2), "image/jpeg")
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):  # noqa: N802
            if urlparse(self.path).path != "/api/decisions" or not self._ok_token():
                return self.send_error(HTTPStatus.FORBIDDEN)
            n = int(self.headers.get("content-length", "0"))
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

        def _file(self, p: Path, ctype: str, ranged: bool = False):
            if not p.exists():
                return self.send_error(HTTPStatus.NOT_FOUND)
            size = p.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("range") if ranged else None
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng or "")
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = size - int(m.group(2))
                end = min(end, size - 1)
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("content-range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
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
