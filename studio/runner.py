"""Where the heavy work runs: `--runner local` (the default) or `--runner remote`.

Only one piece of work can leave the machine: LivePortrait, the GPU-heavy middle of the
mascot step. With `--runner remote` the mascot step still cuts the driving clips and joins the
chunks on this machine, but sends the animation to the configured worker: the short low-resolution
driving clips and the mascot image go up, the animated chunks come back. The screen recording,
the transcript, the privacy scan and the final render never leave the machine.

The choice travels to `studio make`'s per-step processes in $STUDIO_RUNNER.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .remote.client import RemoteConfig, RemoteError, RemoteRunner

RUNNERS = ("local", "remote")
ENV = "STUDIO_RUNNER"
# Steps whose heavy part a remote runner takes off the machine.
OFFLOADED_STEPS = frozenset({"mascot"})


def selected(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    kind = env.get(ENV) or "local"
    if kind not in RUNNERS:
        raise SystemExit(f"{ENV} must be one of: {', '.join(RUNNERS)}")
    return kind


def offloads(step: str, env: Mapping[str, str] | None = None) -> bool:
    """True when this step's heavy part runs elsewhere, so it needs no heavy slot on this machine."""
    return selected(env) == "remote" and step in OFFLOADED_STEPS


def remote_client(
    env: Mapping[str, str] | None = None, keychain: Callable[[str], str | None] | None = None
) -> RemoteRunner:
    """The configured worker. Fails with what's missing before any work starts."""
    config = RemoteConfig.load(env, keychain) if keychain else RemoteConfig.load(env)
    return RemoteRunner(config)


def _rel(prefix: str, path: Path, used: set[str]) -> str:
    rel = f"{prefix}/{path.name}"
    if rel in used:
        raise RemoteError(f"two files would both be sent as {rel}")
    used.add(rel)
    return rel


def liveportrait_remote(spec: Mapping[str, Any], client: RemoteRunner) -> None:
    """Run an lp_worker spec ({source, options, jobs:[{driving, output}]}) on the remote worker.

    Chunks whose output already exists are skipped, as lp_worker does locally, so a stopped
    run resumes. All remaining chunks go in one job, so the GPU starts once.
    """
    todo = [j for j in spec["jobs"] if not Path(j["output"]).exists()]
    if not todo:
        return
    used: set[str] = set()
    source = Path(spec["source"])
    source_rel = _rel("source", source, used)
    inputs = {source_rel: source}
    outputs: dict[str, Path] = {}
    jobs = []
    for job in todo:
        driving, output = Path(job["driving"]), Path(job["output"])
        d_rel, o_rel = _rel("driving", driving, used), _rel("chunks", output, used)
        inputs[d_rel] = driving
        outputs[o_rel] = output
        jobs.append({"driving": d_rel, "output": o_rel})
    params = {"source": source_rel, "options": dict(spec.get("options", {})), "jobs": jobs}
    client.run("liveportrait", params, inputs, outputs)
