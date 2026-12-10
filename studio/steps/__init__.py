"""The step registry and the runner that makes every step resumable and measured.

A step is a plain function from files in the work folder to files in the work folder. It
declares its inputs, outputs and parameters, so the runner can skip it when nothing changed,
and so a cloud runner can ship exactly those files to wherever the step runs.
"""

from __future__ import annotations

import json
import resource
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .. import heavy, runner
from ..workdir import Work, fingerprint, write_json


@dataclass
class Step:
    name: str
    summary: str
    run: Callable[[Work], None]
    inputs: Callable[[Work], list[Path]]
    outputs: Callable[[Work], list[Path]]
    params: Callable[[Work], object] = lambda w: None
    heavy: bool = False
    need_gb: float | Callable[[Work], float] = 1.0  # memory the step needs on top of the reserve
    optional_inputs: Callable[[Work], list[Path]] = field(default=lambda w: [])
    enabled: Callable[[Work], bool] = lambda w: True
    # Drops the step's own resume caches; `--force` calls it so a forced step starts from scratch.
    clean: Callable[[Work], None] = lambda w: None
    # With --runner remote, whether this work folder's run of an offloaded step really happens
    # elsewhere (the mascot's lip-sync mode always runs here, so it still takes the heavy slot).
    runs_remote: Callable[[Work], bool] = lambda w: True


REGISTRY: dict[str, Step] = {}
_LOADED = False


def need_gb(step: Step, work: Work) -> float:
    return step.need_gb(work) if callable(step.need_gb) else step.need_gb


def register(step: Step) -> Step:
    REGISTRY[step.name] = step
    return step


def _load() -> None:
    global _LOADED
    _LOADED = True
    from . import (  # noqa: F401  (importing registers the steps)
        audio,
        cap_step,
        captions,
        clips,
        kit,
        look,
        mascot,
        prep,
        privacy,
        render,
        silence,
        thumbnails,
        timeline_step,
        transcribe,
    )


ORDER = [
    "prep-audio",
    "transcribe",
    "cap",
    "silence",
    "timeline",
    "audio",
    "captions",
    "privacy-scan",
    "look",
    "privacy-report",
    "mascot",
    "render",
    "clips",
    "thumbnails",
    "kit",
]


def get(name: str) -> Step:
    if not _LOADED:
        _load()
    if name not in REGISTRY:
        raise SystemExit(f"unknown step {name!r}; steps: {', '.join(ORDER)}")
    return REGISTRY[name]


def state(work: Work, name: str) -> tuple[str, str]:
    """('done' | 'stale' | 'todo' | 'skipped', fingerprint)."""
    step = get(name)
    if not step.enabled(work):
        return "skipped", ""
    inputs = step.inputs(work)
    fp = fingerprint(inputs + [p for p in step.optional_inputs(work) if p.exists()], step.params(work))
    if work.is_done(name, fp, step.outputs(work)):
        return "done", fp
    return ("stale" if work.done_file(name).exists() else "todo"), fp


def run_step(work: Work, name: str, force: bool = False, wait: bool = True) -> dict | None:
    """Run one step in this process (used by `studio step`)."""
    step = get(name)
    if not step.enabled(work):
        print(f"[studio] {name}: not enabled by the plan, skipping", file=sys.stderr)
        return None
    st, fp = state(work, name)
    if st == "done" and not force:
        print(f"[studio] {name}: already done, skipping", file=sys.stderr)
        return None
    missing = [str(p) for p in step.inputs(work) if not Path(p).exists()]
    if missing:
        raise SystemExit(f"{name}: missing inputs: {', '.join(missing)}")
    if force:
        step.clean(work)
    free_before = heavy.free_memory_percent()
    t0 = time.monotonic()
    print(f"[studio] {name}: {step.summary}", file=sys.stderr, flush=True)
    if step.heavy and not (runner.offloads(name) and step.runs_remote(work)):
        with heavy.heavy_slot(name, need_gb(step, work), wait=wait):
            t0 = time.monotonic()  # time the work, not the wait
            step.run(work)
    else:
        step.run(work)
    wall = time.monotonic() - t0
    self_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS
    if sys.platform != "darwin":
        self_rss *= 1024
    u = heavy.USAGE
    metrics = {
        "step": name,
        "heavy": step.heavy,
        "wall_seconds": round(wall, 1),
        "peak_tool_footprint_mb": u.peak_footprint // 2**20,
        "peak_tool_rss_mb": u.max_rss // 2**20,
        "studio_process_rss_mb": self_rss // 2**20,
        "free_memory_pct_before": free_before,
        "free_memory_pct_after": heavy.free_memory_percent(),
        "tools": u.tools,
    }
    outputs = step.outputs(work)
    missing_out = [str(o) for o in outputs if not Path(o).exists()]
    if missing_out:
        raise SystemExit(f"{name}: finished but did not write: {', '.join(missing_out)}")
    # Record the fingerprint taken BEFORE the run: an input edited while the step ran (a review
    # decision, a plan change) must leave the step stale, not look already applied.
    work.mark_done(name, fp, outputs, metrics)
    write_json(work / "metrics" / f"{name}.json", metrics)
    from .. import history

    try:  # every new version of a video goes into history/ (best effort: never fails the step)
        for v in history.snapshot(work, name):
            print(f"[studio] {name}: {v['video']} is now v{v['v']} (history/{v['video']}/)", file=sys.stderr)
    except Exception as e:
        print(f"[studio] {name}: couldn't record the version in history/ ({e})", file=sys.stderr)
    print(f"[studio] {name}: done in {wall:.0f} s", file=sys.stderr, flush=True)
    return metrics


def run_isolated(work: Work, name: str, force: bool = False) -> dict | None:
    """Run one step in its own process under /usr/bin/time -l (used by `studio make`).

    Each step gets a fresh process, so its memory is returned to the system when it ends and
    its peak is measured on its own.
    """
    st, _ = state(work, name)
    if st in ("done", "skipped") and not force:
        print(
            f"[studio] {name}: {'already done' if st == 'done' else 'not enabled'}, skipping", file=sys.stderr
        )
        return None
    cmd = [sys.executable, "-m", "studio", "step", name, str(work.path)] + (["--force"] if force else [])
    timed = [*heavy.time_prefix(), *cmd]
    t0 = time.monotonic()
    # Its own process group: stopping `studio make` stops the step too (SIGTERM to /usr/bin/time
    # alone would orphan it), and the step then stops its tool's group.
    proc = subprocess.Popen(timed, stderr=subprocess.PIPE, text=True, bufsize=1, start_new_session=True)
    kept: list[str] = []
    try:
        assert proc.stderr is not None
        for line in proc.stderr:  # show progress (and lock or memory waits) as it happens
            if _is_time_line(line):
                kept.append(line)
            else:
                sys.stderr.write(line)
                sys.stderr.flush()
        proc.wait()
    except BaseException:
        heavy.kill_group(proc, grace=30)
        raise
    wall = time.monotonic() - t0
    err = "".join(kept)
    if proc.returncode != 0:
        raise SystemExit(f"step {name} failed (exit {proc.returncode})")
    mfile = work / "metrics" / f"{name}.json"
    metrics = json.loads(mfile.read_text()) if mfile.exists() else {"step": name}
    metrics["process_peak_footprint_mb"] = heavy._grab(err, "footprint") // 2**20
    metrics["process_max_rss_mb"] = heavy._grab(err, "rss") // 2**20
    metrics["process_wall_seconds"] = round(wall, 1)
    write_json(mfile, metrics)
    return metrics


def _is_time_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    keys = (
        "real ",
        "maximum resident",
        "average shared",
        "average unshared",
        "page reclaims",
        "page faults",
        "swaps",
        "block input",
        "block output",
        "messages sent",
        "messages received",
        "signals received",
        "voluntary context",
        "involuntary context",
        "instructions retired",
        "cycles elapsed",
        "peak memory",
    )
    return any(k in s for k in keys)
