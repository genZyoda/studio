"""studio's command line."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import config, estimate, heavy, runner, steps
from .lipsync import MODES
from .steps.prep import describe_cap, describe_files, init_work, slug
from .steps.timeline_step import default_plan
from .workdir import Work, read_json, write_json


def _work_for(target: str, name: str | None, mic: str | None = None, camera: str | None = None) -> Work:
    p = Path(target).expanduser()
    if (p / "source.json").exists():
        if mic or camera:
            raise SystemExit("--mic/--camera apply when creating a work folder from a recording")
        return Work(p)
    if (p / "recording-meta.json").exists():
        src = describe_cap(
            p, Path(mic).expanduser() if mic else None, Path(camera).expanduser() if camera else None
        )
        w = Work(config.studio_root() / slug(name or src["name"]))
        init_work(w, src)
        return w
    raise SystemExit(f"{target}: not a Cap recording folder or a studio work folder")


def _ensure_plan(w: Work, plan_file: str | None, mascot: str | None, mode: str | None = None) -> None:
    dest = w / "plan" / "edit.json"
    if plan_file:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(plan_file, dest)
    if not dest.exists():
        write_json(dest, default_plan(w.source["duration"]))
        print(f"[studio] wrote a default plan (whole recording, tightened): {dest}", file=sys.stderr)
    want = {k: v for k, v in (("name", mascot), ("mode", mode)) if v}
    if want:
        plan = read_json(dest)
        cur = plan.get("mascot") or {}
        if any(cur.get(k) != v for k, v in want.items()):
            plan["mascot"] = {**cur, **want}
            write_json(dest, plan)


def cmd_init(a) -> None:
    if a.screen:
        src = describe_files(
            Path(a.screen),
            Path(a.camera) if a.camera else None,
            Path(a.mic) if a.mic else None,
            name=a.name or Path(a.screen).stem,
        )
        w = Work(config.studio_root() / slug(a.name or Path(a.screen).stem))
        init_work(w, src)
    else:
        w = _work_for(a.target, a.name, a.mic, a.camera)
    _ensure_plan(w, a.plan, a.mascot, a.mascot_mode)
    print(w.path)


def _use_runner(kind: str | None) -> None:
    """Pass --runner to this process and the per-step processes; check a remote one now."""
    if kind:
        os.environ[runner.ENV] = kind
    if runner.selected() == "remote":
        runner.remote_client()


def cmd_make(a) -> None:
    _use_runner(a.runner)
    w = _work_for(a.target, a.name, a.mic, a.camera)
    _ensure_plan(w, a.plan, a.mascot, a.mascot_mode)
    order = steps.ORDER
    if a.only:
        order = [s for s in order if s in a.only.split(",")]
    if a.until:
        order = order[: order.index(a.until) + 1]
    force = set((a.force or "").split(",")) - {""}
    results = []
    for name in order:
        m = steps.run_isolated(w, name, force=name in force or "all" in force)
        if m:
            results.append(m)
    _print_metrics(w, order)
    out = w / "out"
    print(f"\nWork folder: {w.path}")
    for p in sorted(out.glob("*.mp4")) if out.exists() else []:
        print(f"Video: {p}")
    if (w / "privacy" / "report.html").exists():
        print(f"Privacy report: {w / 'privacy' / 'report.html'}  (review with: studio review {w.path})")
    if (w / "kit" / "upload-kit.md").exists():
        print(f"Upload kit: {w / 'kit' / 'upload-kit.md'}")


def cmd_step(a) -> None:
    _use_runner(a.runner)
    w = Work(Path(a.workdir))
    steps.run_step(w, a.name, force=a.force, wait=not a.no_wait)


def cmd_estimate(a) -> None:
    print(estimate.report(Path(a.target).expanduser(), a.coverage))


def cmd_status(a) -> None:
    w = Work(Path(a.workdir))
    for name in steps.ORDER:
        st, _ = steps.state(w, name)
        print(f"{name:16s} {st}")


def _print_metrics(w: Work, order: list[str]) -> None:
    rows = []
    for name in order:
        f = w / "metrics" / f"{name}.json"
        if f.exists():
            rows.append(json.loads(f.read_text()))
    if not rows:
        return
    print(
        "\n| step | heavy | wall (s) | peak memory, largest tool (MB) | peak memory, step process (MB) | free before → after |"
    )
    print("|---|---|---:|---:|---:|---|")
    for m in rows:
        print(
            f"| {m['step']} | {'yes' if m.get('heavy') else 'no'} | {m.get('wall_seconds', '')} | "
            f"{m.get('peak_tool_footprint_mb', '')} | {m.get('process_peak_footprint_mb', m.get('studio_process_rss_mb', ''))} | "
            f"{m.get('free_memory_pct_before')}% → {m.get('free_memory_pct_after')}% |"
        )


def cmd_metrics(a) -> None:
    _print_metrics(Work(Path(a.workdir)), steps.ORDER)


def cmd_review(a) -> None:
    from .report import write_report
    from .review import serve

    w = Work(Path(a.workdir))
    if not (w / "privacy" / "flags.json").exists():
        raise SystemExit("no privacy scan yet: run `studio step privacy-scan <workdir>` first")
    write_report(w)
    serve(w, a.port, open_browser=not a.no_open)


def cmd_steps(a) -> None:
    for name in steps.ORDER:
        s = steps.get(name)
        print(f"{name:16s} {'heavy' if s.heavy else 'light'}  {s.summary}")


def cmd_mascots(a) -> None:
    root = config.mascots_dir()
    if a.add:
        d = root / a.add
        d.mkdir(parents=True, exist_ok=True)
        img = Path(a.image).expanduser()
        shutil.copyfile(img, d / ("open" + img.suffix))
        spec = {"image": "open" + img.suffix}
        if a.still:
            st = Path(a.still).expanduser()
            shutil.copyfile(st, d / ("still" + st.suffix))
            spec["still"] = "still" + st.suffix
        write_json(d / "mascot.json", spec)
        print(f"added mascot {a.add} in {d}")
        return
    if not root.exists():
        print(f"no mascots yet in {root}; add one with: studio mascots --add NAME --image open-mouth.png")
        return
    for d in sorted(root.iterdir()):
        if (d / "mascot.json").exists():
            print(d.name)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="studio", description="Local, memory-safe video pipeline.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("make", help="run every step for a recording (skips what's already done)")
    s.add_argument("target", help="a Cap recording folder (.cap) or a studio work folder")
    s.add_argument("--name", help="work folder name (default: from the recording)")
    s.add_argument("--plan", help="editorial plan JSON to use (copied to plan/edit.json)")
    s.add_argument("--mascot", help="mascot name (a folder under the mascots folder)")
    s.add_argument(
        "--mascot-mode", choices=MODES, help="lipsync (default: mouth shapes from the audio) or liveportrait"
    )
    s.add_argument("--mic", help="use this file's audio instead of the recording's mic track")
    s.add_argument("--camera", help="use this camera video instead of the recording's camera track")
    s.add_argument("--until", choices=steps.ORDER, help="stop after this step")
    s.add_argument("--only", help="comma-separated steps to run")
    s.add_argument("--force", help="comma-separated steps to redo even if done ('all' for every step)")
    s.add_argument(
        "--runner",
        choices=runner.RUNNERS,
        help="where face-copy (LivePortrait) animation runs: here (default) or a remote GPU worker (docs/cloud.md)",
    )
    s.set_defaults(fn=cmd_make)

    s = sub.add_parser(
        "estimate",
        help="time and cost of a recording here, on a rented GPU and as a hosted service, before it runs",
    )
    s.add_argument("target", help="a Cap recording folder, a studio work folder or a video file")
    s.add_argument(
        "--coverage",
        type=float,
        default=None,
        help="share of the video with the mascot on screen, 0..1 (default: from the plan, else 1)",
    )
    s.set_defaults(fn=cmd_estimate)

    s = sub.add_parser("init", help="create a work folder for a recording without running anything")
    s.add_argument("target", nargs="?", default="")
    s.add_argument("--screen")
    s.add_argument("--camera")
    s.add_argument("--mic")
    s.add_argument("--name")
    s.add_argument("--plan")
    s.add_argument("--mascot")
    s.add_argument("--mascot-mode", choices=MODES)
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("step", help="run one step on a work folder")
    s.add_argument("name", choices=steps.ORDER)
    s.add_argument("workdir")
    s.add_argument("--force", action="store_true")
    s.add_argument(
        "--no-wait", action="store_true", help="fail instead of waiting for memory or the heavy lock"
    )
    s.add_argument(
        "--runner",
        choices=runner.RUNNERS,
        help="where face-copy (LivePortrait) animation runs: here (default) or a remote GPU worker (docs/cloud.md)",
    )
    s.set_defaults(fn=cmd_step)

    s = sub.add_parser("status", help="which steps are done, stale or still to do")
    s.add_argument("workdir")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("metrics", help="per-step time and peak memory")
    s.add_argument("workdir")
    s.set_defaults(fn=cmd_metrics)

    s = sub.add_parser("review", help="open the privacy report; choices save for the next render")
    s.add_argument("workdir")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--no-open", action="store_true")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("steps", help="list the steps")
    s.set_defaults(fn=cmd_steps)

    s = sub.add_parser("mascots", help="list mascots, or add one")
    s.add_argument("--add", metavar="NAME")
    s.add_argument("--image", help="mascot image with its mouth open")
    s.add_argument("--still", help="optional closed-mouth image for moments without speech")
    s.set_defaults(fn=cmd_mascots)

    a = p.parse_args(argv)
    if a.cmd == "mascots" and a.add and not a.image:
        p.error("--add needs --image")
    heavy.exit_on_sigterm()
    a.fn(a)
