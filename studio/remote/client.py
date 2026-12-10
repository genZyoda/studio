"""Client for the remote-runner protocol: runs one step on a remote worker.

Files stream to and from disk in chunks; nothing is held whole in memory. The remote copy of
every input and output is deleted when the step ends, whether it succeeded or not.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .protocol import API_PREFIX, CHUNK, REMOTE_STEPS, sha256_file, valid_job_id, valid_path

KEYCHAIN_SERVICE_URL = "studio-remote-url"
KEYCHAIN_SERVICE_TOKEN = "studio-remote-token"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class RemoteError(Exception):
    pass


def _keychain(service: str) -> str | None:
    """A secret from the OS keychain: the macOS Keychain (`security`), or the Secret Service on
    Linux (`secret-tool lookup service <name>`). Windows: use the environment variables."""
    if sys.platform == "darwin":
        cmd = ["security", "find-generic-password", "-s", service, "-w"]
    elif sys.platform.startswith("linux"):
        cmd = ["secret-tool", "lookup", "service", service]
    else:
        return None
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


@dataclass(frozen=True)
class RemoteConfig:
    url: str
    token: str = field(repr=False)
    poll_interval_s: float = 2.0
    poll_max_interval_s: float = 30.0
    timeout_s: float = 6 * 3600.0
    max_output_bytes: int = 20 * 1024**3

    @classmethod
    def load(
        cls, env: Mapping[str, str] | None = None, keychain: Callable[[str], str | None] = _keychain
    ) -> RemoteConfig:
        """Endpoint and token from the environment, else the OS keychain. Never from repo files."""
        env = os.environ if env is None else env
        url = env.get("STUDIO_REMOTE_URL") or keychain(KEYCHAIN_SERVICE_URL)
        token = env.get("STUDIO_REMOTE_TOKEN") or keychain(KEYCHAIN_SERVICE_TOKEN)
        missing = [n for n, v in (("STUDIO_REMOTE_URL", url), ("STUDIO_REMOTE_TOKEN", token)) if not v]
        if missing or url is None or token is None:
            raise RemoteError(
                "--runner remote needs "
                + " and ".join(missing)
                + f" (environment, or keychain items {KEYCHAIN_SERVICE_URL} / {KEYCHAIN_SERVICE_TOKEN})"
            )
        return cls(url=url, token=token)


class RemoteRunner:
    def __init__(self, config: RemoteConfig, sleep: Callable[[float], None] = time.sleep) -> None:
        parts = urlsplit(config.url)
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            raise RemoteError("remote URL must be http(s)://host[:port]")
        if parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
            raise RemoteError("refusing to send footage over plain http to a non-local host")
        self.config = config
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port
        self.base = parts.path.rstrip("/")
        self.sleep = sleep

    # -- HTTP ---------------------------------------------------------------------------

    def _connection(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=120)
        return http.client.HTTPConnection(self.host, self.port, timeout=120)

    def _request(
        self, method: str, path: str, body: Any = None, length: int | None = None, json_body: Any = None
    ) -> tuple[int, http.client.HTTPResponse, http.client.HTTPConnection]:
        headers = {"Authorization": f"Bearer {self.config.token}"}
        if json_body is not None:
            body = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
            length = len(body)
        headers["Content-Length"] = str(length or 0)
        conn = self._connection()
        try:
            conn.request(method, self.base + API_PREFIX + path, body=body, headers=headers)
            response = conn.getresponse()
        except OSError as exc:
            conn.close()
            raise RemoteError(f"{method} {path or '/'} failed: {type(exc).__name__}") from exc
        return response.status, response, conn

    def _json(
        self, method: str, path: str, json_body: Any = None, ok: tuple[int, ...] = (200,)
    ) -> dict[str, Any]:
        status, response, conn = self._request(method, path, json_body=json_body)
        try:
            raw = response.read(1024 * 1024)
        finally:
            conn.close()
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise RemoteError(f"{method} {path or '/'}: invalid JSON from server") from exc
        if status not in ok or not isinstance(data, dict):
            message = data.get("error") if isinstance(data, dict) else None
            raise RemoteError(f"{method} {path or '/'}: HTTP {status} {message or ''}".rstrip())
        return data

    # -- Steps --------------------------------------------------------------------------

    def run(
        self, step: str, params: Mapping[str, Any], inputs: Mapping[str, Path], outputs: Mapping[str, Path]
    ) -> None:
        """Run `step` remotely.

        `inputs` and `outputs` map paths relative to the step's work folder to local files.
        Each output is downloaded, checked and moved into place; nothing is left half-written.
        """
        if step not in REMOTE_STEPS:
            raise RemoteError(f"step {step!r} always runs locally")
        for rel, path in inputs.items():
            if not valid_path(rel):
                raise RemoteError(f"input path {rel!r} is not a plain relative path")
            if not path.is_file():
                raise RemoteError(f"input {rel!r} is missing")
        if not outputs or not all(valid_path(rel) for rel in outputs):
            raise RemoteError("outputs must be plain relative paths")
        manifest = [
            {"path": r, "sha256": sha256_file(p), "size": p.stat().st_size} for r, p in inputs.items()
        ]
        body = {"step": step, "params": dict(params), "inputs": manifest, "outputs": sorted(outputs)}
        job_id = self._json("POST", "", json_body=body, ok=(201,)).get("id")
        if not valid_job_id(job_id):
            raise RemoteError("server returned an invalid job id")
        try:
            for rel, path in inputs.items():
                self._upload(job_id, rel, path)
            self._json("POST", f"/{job_id}/start", ok=(202,))
            announced = self._wait(job_id)
            self._download_all(job_id, announced, outputs)
        finally:
            self.delete(job_id)

    def delete(self, job_id: str) -> None:
        try:
            self._json("DELETE", f"/{job_id}")
        except RemoteError:
            pass  # best effort; the server sweeps jobs older than a day (server.JOB_TTL_S)

    def _upload(self, job_id: str, rel: str, path: Path) -> None:
        size = path.stat().st_size
        with path.open("rb") as handle:
            status, response, conn = self._request("PUT", f"/{job_id}/inputs/{rel}", body=handle, length=size)
            try:
                response.read(64 * 1024)
            finally:
                conn.close()
        if status != 200:
            raise RemoteError(f"upload of {rel!r} failed: HTTP {status}")

    def _wait(self, job_id: str) -> list[dict[str, Any]]:
        deadline = time.monotonic() + self.config.timeout_s
        interval = self.config.poll_interval_s
        while True:
            data = self._json("GET", f"/{job_id}")
            status = data.get("status")
            if status == "done":
                outputs = data.get("outputs")
                if not isinstance(outputs, list):
                    raise RemoteError("server finished without an outputs list")
                return outputs
            if status == "failed":
                raise RemoteError(f"remote step failed: {data.get('error') or 'unknown error'}")
            if status not in {"created", "queued", "running"}:
                raise RemoteError(f"unknown job status {status!r}")
            if time.monotonic() > deadline:
                raise RemoteError("remote step timed out")
            self.sleep(interval)
            interval = min(interval * 1.5, self.config.poll_max_interval_s)

    def _download_all(self, job_id: str, announced: list[Any], outputs: Mapping[str, Path]) -> None:
        entries: dict[str, tuple[str, int]] = {}
        for item in announced:
            rel = item.get("path") if isinstance(item, dict) else None
            digest = item.get("sha256") if isinstance(item, dict) else None
            size = item.get("size") if isinstance(item, dict) else None
            if not isinstance(rel, str) or rel not in outputs or rel in entries:
                raise RemoteError("server returned an output that was not asked for")
            if not isinstance(digest, str) or not isinstance(size, int) or size < 0:
                raise RemoteError("server returned an invalid output entry")
            entries[rel] = (digest, size)
        if set(entries) != set(outputs):
            raise RemoteError("server did not return every output")
        if sum(size for _, size in entries.values()) > self.config.max_output_bytes:
            raise RemoteError("outputs exceed the size limit")
        for rel, (digest, size) in entries.items():
            self._download(job_id, rel, digest, size, outputs[rel])

    def _download(self, job_id: str, rel: str, digest: str, size: int, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        status, response, conn = self._request("GET", f"/{job_id}/outputs/{rel}")
        try:
            if status != 200:
                raise RemoteError(f"download of {rel!r} failed: HTTP {status}")
            written = 0
            with partial.open("wb") as handle:
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > size:
                        raise RemoteError(f"{rel!r} is larger than announced")
                    handle.write(chunk)
            if written != size or sha256_file(partial) != digest:
                raise RemoteError(f"{rel!r} failed its checksum")
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        finally:
            conn.close()
        os.replace(partial, target)
