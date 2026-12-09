"""One folder per recording, and the bookkeeping that makes every step resumable.

Layout of a work folder (all paths relative to it):

  source.json              what the recording is made of (studio init)
  plan/edit.json           the editorial plan (written by a person or an agent)
  privacy/decisions.json   the owner's privacy choices (written by the review page)
  .studio/done/<step>.json fingerprint of what each finished step was built from

A step is skipped when its done-file matches the current fingerprint of its inputs and
parameters and all its outputs exist. Change an input (a new plan, a privacy decision) and only
the steps downstream of it run again.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

QUICK_HASH_LIMIT = 8 * 2**20  # files larger than this are hashed by size + head + tail


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def write_json(path: Path, data: Any) -> None:
    """Write atomically, so a crash never leaves half a file that looks finished."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def file_fingerprint(path: Path) -> str:
    path = Path(path)
    if not path.exists():
        return "missing"
    if path.is_dir():
        h = hashlib.sha256()
        for p in sorted(path.rglob("*")):
            if p.is_file():
                h.update(str(p.relative_to(path)).encode())
                h.update(file_fingerprint(p).encode())
        return h.hexdigest()[:16]
    size = path.stat().st_size
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as fh:
        if size <= QUICK_HASH_LIMIT:
            h.update(fh.read())
        else:
            h.update(fh.read(2**20))
            fh.seek(size - 2**20)
            h.update(fh.read(2**20))
    return h.hexdigest()[:16]


def fingerprint(inputs: list[Path], params: Any) -> str:
    h = hashlib.sha256()
    for p in inputs:
        h.update(str(p).encode())
        h.update(file_fingerprint(p).encode())
    h.update(json.dumps(params, sort_keys=True, default=str).encode())
    return h.hexdigest()[:20]


class Work:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser().resolve()

    def __truediv__(self, rel: str) -> Path:
        return self.path / rel

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def source(self) -> dict:
        return read_json(self / "source.json")

    @property
    def plan(self) -> dict:
        """plan/edit.json, with the owner's default presenter wherever it names none. The default is
        applied here, as the plan is read, and never written into the file: a later change to the
        owner's config (or a flag) then takes effect, and a default is never mistaken for a choice."""
        p = self / "plan" / "edit.json"
        if not p.exists():
            return {}
        plan = read_json(p)
        if os.environ.get("STUDIO_MASCOT"):  # asking for a mascot in the environment counts too
            return plan
        from .config import user_settings
        from .presenter import apply_default

        return apply_default(plan, user_settings())[0]

    def done_file(self, step: str) -> Path:
        return self / ".studio" / "done" / f"{step}.json"

    def is_done(self, step: str, fp: str, outputs: list[Path]) -> bool:
        d = self.done_file(step)
        if not d.exists():
            return False
        rec = read_json(d)
        return rec.get("fingerprint") == fp and all(Path(o).exists() for o in outputs)

    def mark_done(self, step: str, fp: str, outputs: list[Path], metrics: dict) -> None:
        write_json(
            self.done_file(step),
            {
                "step": step,
                "fingerprint": fp,
                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "outputs": [str(Path(o).relative_to(self.path)) for o in outputs],
                "metrics": metrics,
            },
        )

    def log(self, step: str) -> Path:
        p = self / "logs" / f"{step}.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
