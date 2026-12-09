"""The remote-runner protocol, shared by the client and every server.

    POST   /v1/jobs                      {step, params, inputs:[{path, sha256, size}], outputs:[path]} -> 201 {id}
    PUT    /v1/jobs/{id}/inputs/{path}   raw bytes (checked against sha256 and size)
    POST   /v1/jobs/{id}/start           -> 202
    GET    /v1/jobs/{id}                 -> {id, status, outputs?:[{path, sha256, size}], error?}
    GET    /v1/jobs/{id}/outputs/{path}  raw bytes
    DELETE /v1/jobs/{id}                 deletes every input and output

Every request carries `Authorization: Bearer <token>`. Paths are relative to the step's work
folder, made of plain name segments (no `..`, no absolute paths), so neither side can make
the other read or write outside its own folder.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

API_PREFIX = "/v1/jobs"
CHUNK = 1024 * 1024
# Steps allowed to leave the machine. Everything else always runs locally.
REMOTE_STEPS = frozenset({"liveportrait"})
STATUSES = ("created", "queued", "running", "done", "failed")

# A step as a remote worker runs it: its params; a work folder holding its inputs at their
# relative paths, where it writes its outputs; and `cancelled()`, true once the client deleted
# the job, which a long step checks so it stops instead of writing into a deleted job.
WorkerStep = Callable[[Mapping[str, Any], Path, Callable[[], bool]], None]
MAX_DEPTH = 6

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_JOB_ID = re.compile(r"^[a-f0-9]{32}$")


def valid_path(path: object) -> bool:
    """A relative path of plain segments, e.g. `camera/face.mp4`."""
    if not isinstance(path, str) or not path or len(path) > 512:
        return False
    parts = path.split("/")
    return len(parts) <= MAX_DEPTH and all(_NAME.fullmatch(p) and ".." not in p for p in parts)


def valid_job_id(job_id: object) -> bool:
    return isinstance(job_id, str) and bool(_JOB_ID.fullmatch(job_id))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()
