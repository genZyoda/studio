"""studio's command line."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import autoreview, config, decisions, estimate, heavy, presenter, runner, steps, taste
from .lipsync import MODES
from .steps.prep import describe_cap, describe_files, init_work, slug
from .steps.timeline_step import default_plan
from .workdir import Work, merge_owner_settings, read_json, write_json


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


def _ensure_plan(
    w: Work, plan_file: str | None, mascot: str | None, mode: str | None = None, no_mascot: bool = False
) -> None:
    dest = w / "plan" / "edit.json"
    if plan_file:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(plan_file, dest)
    if not dest.exists():
        write_json(dest, default_plan(w.source["duration"]))
        print(
            f"[studio] wrote a default plan (whole recording, tightened): {dest}\n"
            f"[studio] for an edited cut, have an agent plan it first: studio plan {w.path}",
            file=sys.stderr,
        )
    if plan_file and w.plan_name != "edit":
        print(
            f"[studio] note: the review page picked plan/{w.plan_name}.json, so that plan renders, "
            f"not {dest.name}; pick the edit again with: studio review {w.path}",
            file=sys.stderr,
        )
    dest = w.plan_path  # mascot options change the plan that renders
    if no_mascot:
        if mascot or mode:
            raise SystemExit("--no-mascot can't be combined with --mascot or --mascot-mode")
        plan = read_json(dest)
        if plan.get("mascot") != "none":
            plan["mascot"] = "none"
            write_json(dest, plan)
        return
    want = {k: v for k, v in (("name", mascot), ("mode", mode)) if v}
    if want:
        plan = read_json(dest)
        cur = plan.get("mascot") if isinstance(plan.get("mascot"), dict) else {}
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
    _ensure_plan(w, a.plan, a.mascot, a.mascot_mode, a.no_mascot)
    print(w.path)


def _use_runner(kind: str | None) -> None:
    """Pass --runner to this process and the per-step processes; check a remote one now."""
    if kind:
        os.environ[runner.ENV] = kind
    if runner.selected() == "remote":
        runner.remote_client()


def cmd_make(a) -> None:
    _use_runner(a.runner)
    config.check_ffmpeg()  # a build without libass or drawtext fails here, with how to get one
    w = _work_for(a.target, a.name, a.mic, a.camera)
    _ensure_plan(w, a.plan, a.mascot, a.mascot_mode, a.no_mascot)
    order = steps.ORDER
    if a.only:
        order = [s for s in order if s in a.only.split(",")]
    if a.until:
        order = order[: order.index(a.until) + 1]
    force = set((a.force or "").split(",")) - {""}
    from . import auto_make, history

    reason = a.reason or os.environ.get("STUDIO_MAKE_REASON") or ""
    with auto_make.make_lock(w, say=lambda s: print(s, flush=True)):  # one make per folder at a time
        # history/live.json says what's being made right now; history/ keeps every version of every video
        with history.recording(w, order, reason) as live:
            decisions.sync_privacy(w)  # the render reads privacy/decisions.json
            results = []
            for name in order:
                live.step_start(name)
                m = steps.run_isolated(w, name, force=name in force or "all" in force)
                live.step_end(name, ran=bool(m), seconds=(m or {}).get("wall_seconds"))
                if m:
                    results.append(m)
    _print_metrics(w, order)
    from .review_page import summary, try_write_static

    page, model = try_write_static(w)
    print(f"\nWork folder: {w.path}")
    if page:
        print(f"Review page (read-only as a file): {page}")
    print("\n" + (summary(w, model) if model else f"Review: studio review {w.path}"))
    from . import autoreview

    if (
        autoreview.enabled() and os.environ.get("STUDIO_FROM_REVIEW") != "1"
    ):  # review mode opens by itself (auto_review in the owner's config); a render the review server started has its page open already
        try:
            autoreview.start(w)
        except (Exception, KeyboardInterrupt) as e:  # the make itself is done: never fail it here
            print(f"[studio] review mode didn't start: {e or type(e).__name__}", file=sys.stderr)


def cmd_step(a) -> None:
    _use_runner(a.runner)
    w = Work(Path(a.workdir))
    steps.run_step(w, a.name, force=a.force, wait=not a.no_wait)


PLANNERS = ("agent", "api")


def _keep_owner_settings(plan: dict, current: dict) -> dict:
    notes: list[str] = []
    out = merge_owner_settings(plan, current, notes)
    for n in notes:
        print(f"note: {n}")
    return out


def _review_notes(w: Work, plan: dict, out: Path) -> None:
    """What the owner already decided on the review page, and how it applies to this plan."""
    from .steps.clips import c_name

    dec = decisions.load(w)
    if out.parent == w / "plan" and out.stem != w.plan_name:
        print(
            f"review: the review page picked plan/{w.plan_name}.json, so that plan renders, not "
            f"{out.name}; pick this one in: studio review {w.path}"
        )
    if out != w.plan_path:
        return
    names = {c_name(c, i) for i, c in enumerate(plan.get("clips") or []) if isinstance(c, dict)}
    for name, state in sorted((dec.get("clips") or {}).items()):
        if state == "drop":
            print(
                f"review: clip {name!r} stays dropped"
                if name in names
                else f"review: clip {name!r} was dropped, and this plan has no clip by that name"
            )
    if dec.get("thumbnail"):
        print("review: the picked thumbnail stays picked if this plan still makes the same picture")
    if dec.get("privacy") or dec.get("blurs"):
        print(
            f"review: {len(dec.get('privacy') or {})} privacy choice(s) and "
            f"{len(dec.get('blurs') or [])} drawn blur(s) still apply"
        )


def _words(w: Work) -> list:
    from .timeline import words_from_whisper

    path = w / "transcript" / "words.json"
    if not path.exists():
        raise SystemExit(f"no transcript yet in {w.path}; run: studio plan {w.path}")
    return words_from_whisper(read_json(path))


def _mascot_names() -> list[str]:
    root = config.mascots_dir()
    return sorted(d.name for d in root.iterdir() if (d / "mascot.json").exists()) if root.exists() else []


def _in_work(w: Work, f: str) -> Path:
    p = Path(f).expanduser()
    return p if p.is_absolute() else w / f


def _cap_draft(w: Work, rules, redact) -> list[dict]:
    """Cap's shared takes for the plan request, with private text redacted like the transcript."""
    from . import cap

    doc = cap.load(w) or {}
    out = []
    for t in doc.get("takes", []):
        if not t.get("shared"):
            continue
        title, summary = redact([t.get("title", ""), t.get("summary", "")], rules)
        chapters = [
            {**c, "title": r}
            for c, r in zip(t["chapters"], redact([c["title"] for c in t["chapters"]], rules), strict=True)
        ]
        out.append({**t, "title": title, "summary": summary, "chapters": chapters})
    return out


def cmd_plan(a) -> None:
    from . import planning

    if a.check or a.compare:
        w = Work(Path(a.target).expanduser())
        if not (w / "source.json").exists():
            raise SystemExit(f"{a.target}: not a studio work folder")
        words = _words(w)
        duration = float(w.source["duration"])
    if a.compare:
        pa, pb = (_in_work(w, f) for f in a.compare)
        plans = [read_json(p) for p in (pa, pb)]
        lines = planning.lines(words)

        def said(x: float, y: float) -> str:
            text = " ".join(ln["text"] for ln in lines if x - 0.5 <= ln["t0"] < y)
            return (text[:90] + "…") if len(text) > 90 else text

        c = planning.compare(plans[0], plans[1], duration, words)
        print(planning.compare_text(c, pa.stem, pb.stem, said))
        return
    if a.check:
        src = _in_work(w, a.check)
        try:
            draft = json.loads(src.read_text())
        except FileNotFoundError:
            raise SystemExit(f"{src}: no such plan") from None
        except ValueError as e:
            raise SystemExit(f"{src}: not valid JSON ({e})") from None
        plan, errors, notes = planning.check_plan(draft, duration, words, _mascot_names())
        for n in notes:
            print(f"note: {n}")
        for e in errors:
            print(f"error: {e}")
        if errors:
            raise SystemExit(f"{len(errors)} problem(s) in {src}; fix them and check again")
        out = _in_work(w, a.out)
        plan = _keep_owner_settings(plan, read_json(w / "plan" / "edit.json", {}))
        # The owner's default presenter applies as the plan is read (Work.plan); say what it will be.
        settings = config.user_settings()
        _, notes = presenter.apply_default(plan, settings)
        for n in notes:
            print(f"note: {n}")
        if notes and presenter.is_open(plan) and settings.default_presenter == "mascot":
            if settings.default_mascot not in _mascot_names():
                raise SystemExit(
                    f"your default mascot {settings.default_mascot!r} is not installed "
                    f"({', '.join(_mascot_names()) or 'none are'}); fix default_mascot in "
                    f"{config.user_config_file()} or name a mascot in the plan"
                )
        kept = planning.length(planning.kept_seconds(plan, duration))
        if out.exists() and read_json(out) != plan:
            shutil.copyfile(out, out.with_suffix(".prev.json"))
        write_json(out, plan)
        print(
            f"plan OK: keeps {kept / 60:.1f} of {duration / 60:.1f} min before tightening, "
            f"{len(plan.get('cuts') or [])} cuts, {len(plan.get('clips') or [])} clips, "
            f"{len(plan.get('chapters') or [])} chapters -> {out}"
        )
        _review_notes(w, plan, out)
        if out == w.plan_path:
            print(f"render it with: studio make {w.path}")
        return
    if a.planner == "api":
        print(estimate.planner_report(Path(a.target).expanduser()))
        raise SystemExit(
            "--planner api is not built: studio doesn't call a paid model. Use the default "
            "(--planner agent): the agent running studio writes the plan from the request."
        )
    w = _work_for(a.target, a.name, a.mic, a.camera)
    req = w / "plan" / "request"
    req.mkdir(parents=True, exist_ok=True)  # also switches the look step on
    for name in ("prep-audio", "transcribe", "cap", "privacy-scan", "look"):
        steps.run_isolated(w, name)
    from . import cap

    if cap.offline(w):  # Cap couldn't be reached last time: one more try before the planner reads it
        steps.run_isolated(w, "cap", force=True)
    words = _words(w)
    duration = float(w.source["duration"])
    looked = read_json(w / "look" / "frames.json", {"frames": []})["frames"]
    frames = [{**f, "file": str(w / f["file"])} for f in looked]
    from .privacy_rules import Rules
    from .steps.look import redact

    rules = Rules.load(config.private_terms_file())
    lines = planning.lines(words)
    lines = [
        {**ln, "text": t} for ln, t in zip(lines, redact([ln["text"] for ln in lines], rules), strict=True)
    ]
    text = planning.request_markdown(
        title=w.name,
        duration=duration,
        has_camera=bool(w.source.get("camera")),
        mascots=_mascot_names(),
        text_lines=lines,
        gaps=planning.pauses(words, duration),
        changes=planning.screen_changes(read_json(w / "privacy" / "frames.json", [])),
        frames=frames,
        draft_path=str(w / "plan" / "draft.json"),
        check_cmd=f"studio plan {w.path} --check",
        presenter_line=presenter.request_line(
            config.user_settings(), bool(w.source.get("camera")), _mascot_names()
        ),
        cap_draft=_cap_draft(w, rules, redact),
    )
    (req / "request.md").write_text(text)
    write_json(req / "schema.json", planning.PLAN_SCHEMA)
    print(f"Plan request: {req / 'request.md'} ({len(text) // 1000} kB, {len(frames)} frames)")
    print(
        f"Next: an agent reads it, writes {w / 'plan' / 'draft.json'}, then runs: studio plan {w.path} --check"
    )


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
    from . import autoreview, owner_requests
    from .report import write_report
    from .review import serve
    from .review_page import build, summary, write_static

    if a.stop and not a.workdir:
        stopped = autoreview.stop_all(config.studio_root())
        print("\n".join(f"Stopped review mode for {p}" for p in stopped) or "No review mode running.")
        return
    if a.workdir:
        w = Work(Path(a.workdir).expanduser())
    else:  # the video worked on last
        w = autoreview.latest(config.studio_root())
        if w is None:
            raise SystemExit(f"studio review: no work folders in {config.studio_root()}; give one")
    if not (w / "source.json").exists():
        raise SystemExit(f"{a.workdir}: not a studio work folder")
    if a.stop:
        print("Stopped review mode." if autoreview.stop(w) else "No review mode running for it.")
        return
    picked = a.picked_up if a.picked_up is not None else a.handled
    if picked is not None:
        if not picked:
            raise SystemExit("studio review --picked-up: give the ids --summary listed (or `all`)")
        n = owner_requests.mark_picked_up(w, None if picked == ["all"] else picked)
        print(f"Marked {n} comment{'' if n == 1 else 's'} picked up.")
        taste.sync_detached(w)
        return
    if a.done is not None:
        if not a.done or not (a.reply or "").strip():
            raise SystemExit("studio review --done ID... --reply 'what changed': both are needed")
        n = owner_requests.mark_done(w, a.done, a.reply)
        print(f"Marked {n} comment{'' if n == 1 else 's'} done.")
        taste.sync_detached(w)
        return
    if a.remove:
        n = owner_requests.remove(w, a.remove)
        print(f"Removed {n} comment{'' if n == 1 else 's'}.")
        taste.sync_detached(w)
        return
    if a.link:  # the page's link, starting the server in the background if it isn't running
        info = autoreview.start(w, open_page=False, quiet=True)
        if not info:
            raise SystemExit(
                f"studio review: the review server didn't start; see {w / 'review' / 'server.log'}"
            )
        print(autoreview.url(info))
        return
    if not a.summary:
        running = autoreview.live(w)
        if running:  # one server per work folder: reuse it
            link = autoreview.url(running)
            print(f"Review mode is already running: {link}")
            if not a.no_open and not running.get("watching"):
                autoreview.open_browser(link)
            return
    if (w / "privacy" / "flags.json").exists():
        write_report(w)
    decisions.sync_privacy(w)
    m = build(w)
    write_static(w, m)
    print(summary(w, m))
    if a.summary:
        return
    serve(
        w,
        a.port,
        open_browser=not a.no_open,
        idle_s=autoreview.idle_seconds() if a.background else None,
    )


def cmd_export(a) -> None:
    """Copy what gets uploaded into export/, only once every privacy flag is decided and rendered."""
    from . import export

    w = Work(Path(a.workdir).expanduser())
    if not (w / "source.json").exists():
        raise SystemExit(f"{a.workdir}: not a studio work folder")
    export.run(w)


def cmd_taste(a) -> None:
    """The owner's taste dataset (studio/taste.py): sync a work folder, flush, export, status."""
    if a.action == "export":
        out, n = taste.export(Path(a.out).expanduser() if a.out else None)
        print(f"Wrote {n} examples to {out} (chat fine-tuning JSONL, owner-only; it stays on this machine).")
        return
    if not taste.db_name():
        raise SystemExit(
            f"studio taste: set taste_db in {config.user_config_file()} first (see docs/taste.md)"
        )
    if a.action == "flush":
        r = taste.flush()
    elif a.action == "status":
        failed = taste.last_error()
        print(
            f"database: {taste.db_name()}, waiting to be sent: {taste.pending()}"
            + (f", last failure: {failed.get('error')}" if failed else "")
        )
        return
    else:
        w = Work(Path(a.workdir).expanduser()) if a.workdir else autoreview.latest(config.studio_root())
        if w is None or not (w / "source.json").exists():
            raise SystemExit("studio taste sync: give a studio work folder")
        r = taste.sync(w, full=a.full, patient=a.quiet)  # --quiet: the automatic, detached sync
    if not a.quiet:
        print(
            f"queued {r.get('queued', 0)}, sent {r['sent']}, waiting {taste.pending()}"
            + (f" ({r['error']})" if r.get("error") else "")
        )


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


def _utf8_mode() -> None:
    """Windows reads and writes text in the locale's code page unless Python runs in UTF-8 mode, and
    studio's files (comments, titles, transcripts) are UTF-8: run again in UTF-8 mode. Every step
    process studio starts inherits it."""
    if sys.platform != "win32" or sys.flags.utf8_mode or os.environ.get("PYTHONUTF8") == "0":
        return
    import subprocess

    env = {**os.environ, "PYTHONUTF8": "1"}
    raise SystemExit(subprocess.call([sys.executable, "-X", "utf8", "-m", "studio", *sys.argv[1:]], env=env))


def main(argv: list[str] | None = None) -> None:
    if argv is None:
        _utf8_mode()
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
    s.add_argument(
        "--no-mascot",
        action="store_true",
        help="no mascot: show the speaker's own camera (sets mascot: none)",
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
    s.add_argument(
        "--reason",
        help="why this make runs, in a few words; shown beside the new versions in the project history",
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
    s.add_argument("--no-mascot", action="store_true")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser(
        "plan",
        help="have an agent decide the edit: write the plan request, check a plan, or compare two",
        description=(
            "Without options: run what the request needs (transcript, privacy scan, frames) and write "
            "plan/request/request.md for the agent running studio. The agent writes plan/draft.json; "
            "--check validates it and installs it as plan/edit.json. See docs/planning.md."
        ),
    )
    s.add_argument("target", help="a Cap recording folder or a studio work folder")
    s.add_argument("--name", help="work folder name (default: from the recording)")
    s.add_argument("--mic")
    s.add_argument("--camera")
    s.add_argument(
        "--planner",
        choices=PLANNERS,
        default="agent",
        help="agent (default): the agent running studio writes the plan; api: a paid service (not built)",
    )
    s.add_argument(
        "--check",
        nargs="?",
        const="plan/draft.json",
        metavar="FILE",
        help="check a plan (default plan/draft.json)",
    )
    s.add_argument("--out", default="plan/edit.json", help="where --check installs a passing plan")
    s.add_argument(
        "--compare", nargs=2, metavar=("A", "B"), help="compare two plans (paths in the work folder)"
    )
    s.set_defaults(fn=cmd_plan)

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

    s = sub.add_parser(
        "review",
        help="open the review page (what needs you, the video, edits, clips, thumbnails, kit, privacy)",
        description=(
            "Serve the review page on 127.0.0.1. Choices save to review/decisions.json and the next "
            "`studio make` applies them. See docs/review.md."
        ),
    )
    s.add_argument("workdir", nargs="?")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--no-open", action="store_true", help="don't open the browser")
    s.add_argument(
        "--summary",
        action="store_true",
        help="print what needs you, and the new requests from the page, and exit",
    )
    s.add_argument(
        "--picked-up",
        nargs="*",
        metavar="ID",
        help="mark these comments picked up (the ids --summary lists, or `all`)",
    )
    s.add_argument("--handled", nargs="*", metavar="ID", help=argparse.SUPPRESS)  # the old name
    s.add_argument("--done", nargs="*", metavar="ID", help="mark these comments done (with --reply)")
    s.add_argument("--reply", help="with --done: what changed, shown on the comment")
    s.add_argument("--remove", nargs="+", metavar="ID", help="delete these comments")
    s.add_argument(
        "--link", action="store_true", help="print the page's link, starting review mode if needed"
    )
    s.add_argument(
        "--stop", action="store_true", help="stop review mode for this work folder (or, without one, all)"
    )
    s.add_argument("--background", action="store_true", help=argparse.SUPPRESS)  # review mode's own server
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser(
        "export",
        help="copy the video, clips, thumbnail and kit into export/ (refuses while privacy flags are undecided)",
    )
    s.add_argument("workdir")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("taste", help="the owner's editing taste as a dataset (sync, flush, export, status)")
    s.add_argument("action", choices=("sync", "flush", "export", "status"))
    s.add_argument("workdir", nargs="?", help="sync: the work folder (default: the latest)")
    s.add_argument("--full", action="store_true", help="sync: send every row again")
    s.add_argument("--out", help="export: where to write the JSONL")
    s.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_taste)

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
