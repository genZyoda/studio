"""Reference server for the remote-runner protocol.

`JobStore` is the protocol's logic with no web framework. Its state lives on disk, one folder
per job with a `job.json`, so the web front and the GPU worker can be different processes
or machines sharing a volume. `serve()` wraps it in the standard library's HTTP server. That
is the local mock used in tests, and is enough for a GPU box we own (behind TLS). The Modal
app (`modal_app.py`) wraps the same store in a Modal web endpoint.
"""

from __future__ import annotations

import hmac
import json
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .protocol import API_PREFIX, CHUNK, REMOTE_STEPS, WorkerStep, sha256_file, valid_job_id, valid_path

MAX_JSON_BYTES = 1024 * 1024
# Jobs older than this are removed whatever their state: past the client's own timeout, so
# nothing is still waiting on them. The backstop for a client that never sent DELETE.
JOB_TTL_S = 24 * 3600.0
TOMBSTONES = ".deleted"
HANDLES = ".handles"
SWEEP_EVERY_S = 3600.0


class MissingOutputs(Exception):
    """The step finished without writing every output it was asked for."""


class ProtocolError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class JobStore:
    """Jobs on disk: `<root>/<id>/job.json` and `<root>/<id>/work/`, the step's work folder.

    Inputs land in the work folder at their relative paths; the step writes its outputs there.
    `steps` maps a step name to the function that runs it. `launch(job_id)` starts a job's
    work and may return a handle (kept in `job.json`); by default a thread in this process
    calls `execute`. Modal passes a function that spawns the GPU worker instead, and
    `cancel(handle)` to stop it. `sync_in`/`sync_out` let a shared volume reload before reads
    and commit after writes.

    Deleting a job leaves a tombstone in `<root>/.deleted/`, stops the work (`cancel` with
    the launch handle, which only the front writes, in `<root>/.handles/`; and the step's
    `cancelled()` turns true), and removes its folder. If a step still writes after that,
    `execute` removes the folder again when the step ends, however it ends. Jobs older than
    `ttl_s` (by the creation time recorded in `job.json`, not file times) are swept on every
    create and delete, and by `serve()`'s timer or the Modal app's schedule.
    """

    def __init__(
        self,
        root: Path,
        steps: Mapping[str, WorkerStep],
        launch: Callable[[str], str | None] | None = None,
        max_input_bytes: int = 20 * 1024**3,
        sync_in: Callable[[], None] = lambda: None,
        sync_out: Callable[[], None] = lambda: None,
        cancel: Callable[[str], None] = lambda handle: None,
        ttl_s: float = JOB_TTL_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.root = root
        self.steps = dict(steps)
        self.launch = launch or self._thread_launch
        self.max_input_bytes = max_input_bytes
        self.sync_in = sync_in
        self.sync_out = sync_out
        self.cancel = cancel
        self.ttl_s = ttl_s
        self.clock = clock
        self._lock = threading.Lock()
        (root / TOMBSTONES).mkdir(parents=True, exist_ok=True)
        (root / HANDLES).mkdir(parents=True, exist_ok=True)

    def _thread_launch(self, job_id: str) -> None:
        threading.Thread(target=self.execute, args=(job_id,), daemon=True).start()

    # -- state ----------------------------------------------------------------------------

    def _dir(self, job_id: str) -> Path:
        if not valid_job_id(job_id):
            raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job")
        return self.root / job_id

    def _read(self, job_id: str) -> dict[str, Any]:
        path = self._dir(job_id) / "job.json"
        try:
            data = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job") from None
        if not isinstance(data, dict):
            raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job")
        return data

    def _write(self, job_id: str, data: dict[str, Any]) -> None:
        path = self._dir(job_id) / "job.json"
        tmp = path.with_name("job.json.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)

    def deleted(self, job_id: str) -> bool:
        return valid_job_id(job_id) and (self.root / TOMBSTONES / job_id).exists()

    def _deleted_now(self, job_id: str) -> bool:
        """`deleted`, after reloading a shared volume. A reload can fail while files are open
        (Modal); the check after the step, with nothing open, is the one that must succeed."""
        try:
            self.sync_in()
        except Exception:
            pass
        return self.deleted(job_id)

    def _update(self, job_id: str, **changes: Any) -> dict[str, Any]:
        with self._lock:
            data = self._read(job_id)
            data.update(changes)
            self._write(job_id, data)
        return data

    # -- protocol -------------------------------------------------------------------------

    def create(self, body: object) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "body must be an object")
        step, params = body.get("step"), body.get("params", {})
        inputs, outputs = body.get("inputs"), body.get("outputs")
        if step not in REMOTE_STEPS or step not in self.steps:
            raise ProtocolError(HTTPStatus.BAD_REQUEST, f"step {step!r} cannot run here")
        if not isinstance(params, dict) or not isinstance(inputs, list) or not inputs:
            raise ProtocolError(
                HTTPStatus.BAD_REQUEST, "params must be an object and inputs a non-empty list"
            )
        if not isinstance(outputs, list) or not outputs or not all(valid_path(o) for o in outputs):
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "outputs must be a non-empty list of relative paths")
        expected: dict[str, dict[str, Any]] = {}
        total = 0
        for item in inputs:
            if not isinstance(item, dict):
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "each input must be an object")
            name, digest, size = item.get("path"), item.get("sha256"), item.get("size")
            if not valid_path(name) or name in expected or name in outputs:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "input paths must be unique relative paths")
            if not isinstance(digest, str) or len(digest) != 64 or not isinstance(size, int) or size < 0:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "each input needs sha256 and size")
            total += size
            expected[name] = {"sha256": digest.lower(), "size": size}
        if total > self.max_input_bytes:
            raise ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "inputs too large")
        self.sweep()
        job_id = uuid.uuid4().hex
        (self.root / job_id / "work").mkdir(parents=True)
        self._write(
            job_id,
            {
                "id": job_id,
                "step": step,
                "params": params,
                "expected": expected,
                "outputs": sorted(set(outputs)),
                "received": [],
                "status": "created",
                "error": None,
                "created_at": self.clock(),
            },
        )
        self.sync_out()
        return {"id": job_id}

    def check_input(self, job_id: str, name: str, length: int) -> dict[str, Any]:
        """What an upload must match, or why it is refused, before any of it is read."""
        self.sync_in()
        job = self._read(job_id)
        if self.deleted(job_id):
            raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job")
        if job["status"] != "created" or name not in job["expected"]:
            raise ProtocolError(HTTPStatus.CONFLICT, "unexpected input")
        want = job["expected"][name]
        if length != want["size"]:
            raise ProtocolError(HTTPStatus.BAD_REQUEST, "size does not match")
        return want

    def receive_input(self, job_id: str, name: str, chunks: Iterable[bytes], length: int) -> None:
        """Write one input from `chunks`, check it, and record it."""
        want = self.check_input(job_id, name, length)
        target = self._dir(job_id) / "work" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        written = 0
        try:
            with partial.open("wb") as handle:
                for chunk in chunks:
                    written += len(chunk)
                    if written > length:
                        raise ProtocolError(HTTPStatus.BAD_REQUEST, "upload larger than announced")
                    handle.write(chunk)
            if written != length or sha256_file(partial) != want["sha256"]:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "upload incomplete or checksum mismatch")
            if self.deleted(job_id):
                raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job")
        except OSError:
            partial.unlink(missing_ok=True)
            if self.deleted(job_id):  # the folder went away under the upload
                raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job") from None
            raise
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        os.replace(partial, target)
        try:
            with self._lock:
                job = self._read(job_id)
                job["received"] = sorted(set(job["received"]) | {name})
                self._write(job_id, job)
        except (ProtocolError, OSError):
            # Deleted while uploading: don't leave the file behind.
            shutil.rmtree(self._dir(job_id), ignore_errors=True)
            raise ProtocolError(HTTPStatus.NOT_FOUND, "no such job") from None
        self.sync_out()

    def start(self, job_id: str) -> None:
        self.sync_in()
        with self._lock:
            job = self._read(job_id)
            if job["status"] != "created":
                raise ProtocolError(HTTPStatus.CONFLICT, "already started")
            if set(job["received"]) != set(job["expected"]):
                raise ProtocolError(HTTPStatus.CONFLICT, "inputs missing")
            job["status"] = "queued"
            self._write(job_id, job)
        self.sync_out()
        handle = self.launch(job_id)
        if handle is not None:
            # Its own file, written only here, so a worker saving job.json can't drop it.
            (self.root / HANDLES / job_id).write_text(handle)
            self.sync_out()
            if self._deleted_now(job_id):
                # Deleted while launching: the delete didn't see this handle, so cancel here.
                (self.root / HANDLES / job_id).unlink(missing_ok=True)
                try:
                    self.cancel(handle)
                except Exception:
                    pass
                self.sync_out()

    def execute(self, job_id: str) -> None:
        """Run a queued job to completion. Called by the launcher, in whatever process has the GPU."""
        self.sync_in()
        if self.deleted(job_id):
            return
        try:
            job = self._update(job_id, status="running")
        except ProtocolError:
            return  # deleted before it started
        self.sync_out()
        work = self._dir(job_id) / "work"
        result: dict[str, Any] = {"status": "failed", "error": "Interrupted"}
        try:
            self.steps[job["step"]](job["params"], work, lambda: self._deleted_now(job_id))
            if not all((work / o).is_file() for o in job["outputs"]):
                raise MissingOutputs
            result = {"status": "done"}
        except Exception as exc:  # reported to the client by type only, never raised into the server
            result = {"status": "failed", "error": type(exc).__name__}
        finally:  # also when the provider cancels the call
            self._finish(job_id, result)

    def _finish(self, job_id: str, result: dict[str, Any]) -> None:
        if self._deleted_now(job_id):
            # Deleted while running: whatever the step wrote since goes too.
            shutil.rmtree(self._dir(job_id), ignore_errors=True)
        else:
            try:
                self._update(job_id, **result)
            except (ProtocolError, OSError):
                shutil.rmtree(self._dir(job_id), ignore_errors=True)  # removed meanwhile
        self.sync_out()

    def status(self, job_id: str) -> dict[str, Any]:
        self.sync_in()
        job = self._read(job_id)
        body: dict[str, Any] = {"id": job["id"], "status": job["status"]}
        if job["status"] == "done":
            work = self._dir(job_id) / "work"
            body["outputs"] = [
                {"path": o, "sha256": sha256_file(work / o), "size": (work / o).stat().st_size}
                for o in job["outputs"]
            ]
        if job.get("error"):
            body["error"] = job["error"]
        return body

    def output_path(self, job_id: str, name: str) -> Path:
        self.sync_in()
        job = self._read(job_id)
        path = self._dir(job_id) / "work" / name
        if job["status"] != "done" or name not in job["outputs"] or not path.is_file():
            raise ProtocolError(HTTPStatus.NOT_FOUND, "no such output")
        return path

    def delete(self, job_id: str) -> None:
        """Stop the job if it is running and remove everything it holds."""
        folder = self._dir(job_id)
        try:
            self.sync_in()  # best effort: a delete must not fail because the volume is busy
        except Exception:
            pass
        (self.root / TOMBSTONES / job_id).write_text(repr(self.clock()))
        handle_file = self.root / HANDLES / job_id
        try:
            handle = handle_file.read_text().strip()
        except FileNotFoundError:
            handle = ""
        if handle:
            try:
                self.cancel(handle)  # a finished call ignores it
            except Exception:
                pass  # best effort; the tombstone, the worker's own check and the sweep still apply
        handle_file.unlink(missing_ok=True)
        shutil.rmtree(folder, ignore_errors=True)
        self.sweep()
        self.sync_out()

    def sweep(self) -> None:
        """Remove jobs, tombstones and handles older than the TTL."""
        cutoff = self.clock() - self.ttl_s
        for entry in list(self.root.iterdir()):
            if entry.name in (TOMBSTONES, HANDLES):
                for item in list(entry.iterdir()):
                    if entry.name == HANDLES and (self.root / item.name).exists():
                        continue  # its job is still there
                    if _recorded_time(item) < cutoff:
                        item.unlink(missing_ok=True)
            elif valid_job_id(entry.name) and self._created_at(entry) < cutoff:
                shutil.rmtree(entry, ignore_errors=True)

    def sweep_now(self) -> None:
        self.sync_in()
        self.sweep()
        self.sync_out()

    def _created_at(self, folder: Path) -> float:
        try:
            value = json.loads((folder / "job.json").read_text()).get("created_at")
            if isinstance(value, (int, float)):
                return float(value)
        except (OSError, ValueError, AttributeError):
            pass
        return _recorded_time(folder)  # half-written or foreign: fall back to the file time


def _recorded_time(path: Path) -> float:
    """The time written into a tombstone, else the file's modification time."""
    try:
        if path.is_file():
            return float(path.read_text().strip())
    except (OSError, ValueError):
        pass
    try:
        return path.stat().st_mtime
    except OSError:
        return float("inf")


# -- standard-library HTTP front ------------------------------------------------------------


def _read_chunks(stream: Any, length: int) -> Iterable[bytes]:
    remaining = length
    while remaining:
        chunk = stream.read(min(CHUNK, remaining))
        if not chunk:
            return
        remaining -= len(chunk)
        yield chunk


def make_handler(store: JobStore, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return  # no request log: nothing about the footage belongs in one

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            return header.startswith("Bearer ") and hmac.compare_digest(header[7:].encode(), token.encode())

        def _send_json(self, status: HTTPStatus, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _length(self) -> int:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "bad length") from None
            if length < 0:
                raise ProtocolError(HTTPStatus.BAD_REQUEST, "bad length")
            return length

        def _handle(self, method: str) -> None:
            try:
                if not self._authorized():
                    raise ProtocolError(HTTPStatus.UNAUTHORIZED, "unauthorized")
                if not self.path.startswith(API_PREFIX):
                    raise ProtocolError(HTTPStatus.NOT_FOUND, "not found")
                parts = [p for p in self.path[len(API_PREFIX) :].split("/", 3) if p]
                if method == "POST" and parts == []:
                    length = self._length()
                    if length > MAX_JSON_BYTES:
                        raise ProtocolError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
                    try:
                        body = json.loads(self.rfile.read(length) or b"null")
                    except json.JSONDecodeError:
                        raise ProtocolError(HTTPStatus.BAD_REQUEST, "invalid JSON") from None
                    self._send_json(HTTPStatus.CREATED, store.create(body))
                elif method == "PUT" and len(parts) == 3 and parts[1] == "inputs":
                    length = self._length()
                    store.receive_input(parts[0], parts[2], _read_chunks(self.rfile, length), length)
                    self._send_json(HTTPStatus.OK, {"ok": True})
                elif method == "POST" and len(parts) == 2 and parts[1] == "start":
                    store.start(parts[0])
                    self._send_json(HTTPStatus.ACCEPTED, {"ok": True})
                elif method == "GET" and len(parts) == 1:
                    self._send_json(HTTPStatus.OK, store.status(parts[0]))
                elif method == "GET" and len(parts) == 3 and parts[1] == "outputs":
                    path = store.output_path(parts[0], parts[2])
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(path.stat().st_size))
                    self.end_headers()
                    with path.open("rb") as handle:
                        shutil.copyfileobj(handle, self.wfile, CHUNK)
                elif method == "DELETE" and len(parts) == 1:
                    store.delete(parts[0])
                    self._send_json(HTTPStatus.OK, {"ok": True})
                else:
                    raise ProtocolError(HTTPStatus.NOT_FOUND, "not found")
            except ProtocolError as exc:
                self.close_connection = True  # the request body may be unread
                self._send_json(exc.status, {"error": exc.message})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

    return Handler


def serve(
    store: JobStore, token: str, host: str = "127.0.0.1", port: int = 0, sweep_every_s: float = SWEEP_EVERY_S
) -> ThreadingHTTPServer:
    """Serve in a background thread and return the server (port 0 picks a free port).

    A second thread sweeps expired jobs every `sweep_every_s`, so an abandoned job goes even
    when no new job arrives. Plain HTTP: bind it to localhost, or put TLS in front of it on a
    machine of our own.
    """
    if not token:
        raise ValueError("a token is required")
    server = _Server((host, port), make_handler(store, token))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def sweeper() -> None:
        while not server.stopped.wait(sweep_every_s):
            try:
                store.sweep_now()
            except Exception:
                pass  # try again next time

    threading.Thread(target=sweeper, daemon=True).start()
    return server


class _Server(ThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stopped = threading.Event()

    def server_close(self) -> None:
        self.stopped.set()
        super().server_close()
