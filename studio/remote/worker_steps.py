"""The steps a remote worker runs. Today there is one: `liveportrait`, the GPU-heavy middle of the
mascot step. The light work around it (cutting the camera into driving clips, joining the
animated chunks) stays on the local machine, so only short low-resolution driving clips and the mascot
image leave the machine, never the screen recording.

The worker runs the same `lp_worker.py` studio runs locally, on a work folder holding the shipped
files. It doesn't take the local heavy-step slot: the provider gives each job a machine of
its own.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import config
from .protocol import WorkerStep, valid_path

LP_WORKER = Path(__file__).resolve().parent.parent / "lp_worker.py"

# LivePortrait options a job may set. Anything else (paths, devices, output folders) is the
# worker's business, so a job can't point LivePortrait at files outside its work folder.
ALLOWED_OPTIONS = frozenset(
    {
        "flag_crop_driving_video",
        "flag_normalize_lip",
        "driving_multiplier",
        "flag_pasteback",
        "flag_do_crop",
        "flag_stitching",
        "flag_relative_motion",
        "flag_eye_retargeting",
        "flag_lip_retargeting",
        "flag_use_half_precision",
        "animation_region",
        "driving_option",
        "source_max_dim",
        "source_division",
        "scale",
        "vx_ratio",
        "vy_ratio",
        "scale_crop_driving_video",
        "vx_ratio_crop_driving_video",
        "vy_ratio_crop_driving_video",
    }
)


POLL_S = 5.0


class Cancelled(Exception):
    """The client deleted the job while it ran."""


class JobSpecError(ValueError):
    pass


def lp_spec(params: Mapping[str, Any], work_dir: Path) -> dict[str, Any]:
    """Turn a job's params (relative paths) into lp_worker's spec (absolute paths in work_dir)."""
    source, jobs, options = params.get("source"), params.get("jobs"), params.get("options", {})
    if not valid_path(source) or not isinstance(jobs, list) or not jobs or not isinstance(options, dict):
        raise JobSpecError("liveportrait needs source, jobs and options")
    clean: dict[str, Any] = {}
    for key, value in options.items():
        if key not in ALLOWED_OPTIONS:
            continue
        if not isinstance(value, (bool, int, float, str)) or (isinstance(value, str) and len(value) > 64):
            raise JobSpecError(f"option {key} must be a short scalar")
        clean[key] = value
    out_jobs = []
    for job in jobs:
        if (
            not isinstance(job, dict)
            or not valid_path(job.get("driving"))
            or not valid_path(job.get("output"))
        ):
            raise JobSpecError("each job needs relative driving and output paths")
        out = work_dir / job["output"]
        out.parent.mkdir(parents=True, exist_ok=True)
        out_jobs.append({"driving": str(work_dir / job["driving"]), "output": str(out)})
    return {"source": str(work_dir / source), "options": clean, "jobs": out_jobs}


def liveportrait(
    params: Mapping[str, Any], work_dir: Path, cancelled: Callable[[], bool] = lambda: False
) -> None:
    t = config.tools()
    if not (t.liveportrait_dir and t.liveportrait_python):
        raise RuntimeError(
            "worker has no LivePortrait: set STUDIO_LIVEPORTRAIT_DIR and STUDIO_LIVEPORTRAIT_PYTHON"
        )
    spec = work_dir / "lp-jobs.json"
    spec.write_text(json.dumps(lp_spec(params, work_dir)))
    # The log stays off the job folder: on a shared volume an open file blocks the reload
    # that `cancelled()` needs, and nothing reads the worker's log back anyway.
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            [t.liveportrait_python, str(LP_WORKER), str(spec)],
            cwd=t.liveportrait_dir,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        try:
            while True:
                try:
                    code = proc.wait(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled():
                        raise Cancelled from None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    if code != 0:
        raise subprocess.CalledProcessError(code, "lp_worker")


def worker_steps() -> dict[str, WorkerStep]:
    return {"liveportrait": liveportrait}
