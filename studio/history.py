"""A project's history and live view: every video made from one recording, each with its versions.

One recording is one project, and one project is one work folder. Everything made from it lives
in that folder: the long cut (`out/video.mp4`) and every clip (`clips/<name>-16x9.mp4` and
`-9x16.mp4`), so a long cut with three clips is four videos in the same folder.

  history/versions.json        every version of every video: when it was made, by which make,
                               why, what re-ran, and its file while it is kept
  history/<video>/v<n>.mp4     the kept versions (the newest `history_keep` per video; older ones
                               keep their entry, without the file)
  history/<video>/v<n>.jpg     a small poster frame of each version
  history/<video>/v<n>-9x16.mp4  a clip's vertical cut, beside its wide one
  history/events.jsonl         one line per make and step: started, done, failed
  history/live.json            the make running now: its steps, the one running, how long the
                               last run of each took

A video's id is `main` for the long cut and `clip-<name>` for a clip. A version is recorded only
when the file really changed (by fingerprint), so a make that reuses a clip adds nothing.

The long cut's versions are hard links where the file system allows it (the render writes a new
file and renames it over the old one, so the link keeps the old version at no extra cost until
it's replaced); clips are copied. Nothing here is ever sent anywhere.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .workdir import Work, file_fingerprint, read_json, write_json

KEEP_DEFAULT = 5
VIDEO_ID = re.compile(r"main|clip-[a-z0-9][a-z0-9-]{0,300}")  # clip names: steps.clips.c_name
# Steps that build each kind of video (the live view says which video a running step is making).
MAIN_STEPS = ("timeline", "audio", "captions", "privacy-report", "mascot", "render")
CLIP_STEPS = ("clips",)
_lock = threading.Lock()


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def hdir(w: Work) -> Path:
    return w / "history"


def keep_count() -> int:
    env = os.environ.get("STUDIO_HISTORY_KEEP")
    if env and env.isdigit():
        return max(1, int(env))
    try:
        from .config import user_settings_quiet

        n = user_settings_quiet().history_keep
        if n:
            return n
    except Exception:  # a broken config never breaks a make
        pass
    return KEEP_DEFAULT


# ----------------------------------------------------------------------------- the videos


def _main_file(w: Work) -> Path:
    done = w.done_file("render")
    try:
        outs = json.loads(done.read_text()).get("outputs") or []
        if outs:
            return w / outs[0]
    except (OSError, ValueError, AttributeError):
        pass
    try:
        name = (w.plan.get("output") or {}).get("file") or "video.mp4"
    except Exception:
        name = "video.mp4"
    return w / "out" / str(name)


def _clip_index(w: Work) -> list[dict]:
    try:
        doc = read_json(w / "clips" / "clips.json")
        return [c for c in doc.get("clips") or [] if isinstance(c, dict) and c.get("name")]
    except (FileNotFoundError, ValueError, AttributeError, TypeError):
        return []


def _planned_clips(w: Work) -> list[str]:
    """Clip names in the plan (not dropped), so a clip shows in the project before it's cut."""
    try:
        from .decisions import dropped_clips
        from .steps.clips import c_name

        dropped = dropped_clips(w)
        names = [c_name(c, i) for i, c in enumerate(w.plan.get("clips") or [])]
        return [n for n in names if n not in dropped]
    except Exception:
        return []


def videos(w: Work) -> list[dict]:
    """Every video in this project: the long cut first, then each clip. Each has its id, title,
    kind, the files it is now (relative to the work folder; missing if not made yet)."""
    out = [{"id": "main", "kind": "long", "title": "Long cut", "files": [_rel(w, _main_file(w))]}]
    seen = set()
    for c in _clip_index(w):
        name = str(c["name"])
        seen.add(name)
        out.append(
            {
                "id": f"clip-{name}",
                "kind": "clip",
                "title": name,
                "seconds": c.get("seconds"),
                "files": [f"clips/{f}" for f in c.get("files") or []],
            }
        )
    for name in _planned_clips(w):
        if name not in seen:
            out.append({"id": f"clip-{name}", "kind": "clip", "title": name, "files": []})
    for v in out:
        v["exists"] = bool(v["files"]) and all((w / f).exists() for f in v["files"])
    return out


def _rel(w: Work, p: Path) -> str:
    try:
        return str(Path(p).relative_to(w.path)).replace(os.sep, "/")
    except ValueError:
        return str(p)


# ----------------------------------------------------------------------------- versions


def load(w: Work) -> dict:
    try:
        doc = read_json(hdir(w) / "versions.json")
        if isinstance(doc, dict) and isinstance(doc.get("videos"), dict):
            return doc
    except (FileNotFoundError, ValueError):
        pass
    return {"version": 1, "videos": {}}


def _link_or_copy(src: Path, dst: Path, link: bool) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    tmp.unlink(missing_ok=True)
    if link:
        try:
            os.link(src, tmp)
            os.replace(tmp, dst)
            return
        except OSError:  # another file system, or one without hard links: copy instead
            tmp.unlink(missing_ok=True)
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _poster(video: Path, dst: Path) -> str | None:
    """A small frame from a second into the video, for the project view. Best effort."""
    try:
        from .media import ff

        cmd = ff("-ss", "1", "-i", str(video), "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "5", str(dst))
        subprocess.run(cmd, capture_output=True, timeout=60, check=True)
        return dst.name if dst.exists() else None
    except Exception:
        return None


def _duration(video: Path) -> float | None:
    try:
        from .media import duration

        return round(float(duration(video)), 1)
    except Exception:
        return None


def snapshot(w: Work, step: str, posters: bool = True, reason: str | None = None) -> list[dict]:
    """Record a new version of each video `step` changed. Returns the versions added."""
    if step == "render":
        targets = [("main", [_main_file(w)], True)]
    elif step == "clips":
        targets = [
            (f"clip-{c['name']}", [w / "clips" / f for f in c.get("files") or []], False)
            for c in _clip_index(w)
        ]
    else:
        return []
    live = read_live(w)
    make = live.get("make") or {}
    if make.get("status") != "running" or reason:
        make = {}  # a version made outside a make (studio step, or adopted) isn't that make's
    added = []
    with _lock, _file_lock(w):  # one writer at a time, across processes (a make and a review server)
        doc = load(w)
        for vid, files, link in targets:
            files = [f for f in files if f.exists()]
            if not files or not VIDEO_ID.fullmatch(vid):
                continue
            fp = "+".join(file_fingerprint(f) for f in files)
            entries = doc["videos"].setdefault(vid, [])
            if entries and entries[-1].get("fp") == fp:
                continue
            n = (entries[-1]["v"] + 1) if entries else 1
            vdir = hdir(w) / vid
            kept = []
            for f in files:
                suffix = "-9x16" if f.stem.endswith("-9x16") else ""
                dst = vdir / f"v{n}{suffix}{f.suffix}"
                _link_or_copy(f, dst, link)
                kept.append(_rel(w, dst))
            entry: dict[str, Any] = {
                "v": n,
                "at": now(),
                "fp": fp,
                "files": kept,
                "seconds": _duration(files[0]),
                "bytes": sum(f.stat().st_size for f in files),
                "step": step,
            }
            if posters:
                p = _poster(files[0], vdir / f"v{n}.jpg")
                if p:
                    entry["poster"] = _rel(w, vdir / p)
            if make.get("id"):
                entry["make"] = make["id"]
            if reason or make.get("reason"):
                entry["reason"] = reason or make["reason"]
            if make:
                ran = list(make.get("ran") or [])
                entry["reran"] = ran + ([step] if step not in ran else [])
            entries.append(entry)
            added.append({"video": vid, **entry})
            _prune(w, entries, keep_count())
        write_json(hdir(w) / "versions.json", doc)
    for a in added:
        event(w, "version", video=a["video"], v=a["v"])
    return added


@contextmanager
def _file_lock(w: Work) -> Iterator[None]:
    from .platforms import locked

    p = hdir(w) / ".lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a+b") as fh, locked(fh):
        yield


_adopting: set[str] = set()


def adopt(w: Work, background: bool = False) -> None:
    """A project made before history existed: record what it holds now as each video's first
    version (once; a project with history/versions.json is left alone)."""
    if (hdir(w) / "versions.json").exists() or str(w.path) in _adopting:
        return
    _adopting.add(str(w.path))

    def run() -> None:
        try:
            if w.done_file("render").exists():
                snapshot(w, "render", reason="made before history was kept")
            if (w / "clips" / "clips.json").exists():
                snapshot(w, "clips", reason="made before history was kept")
        except Exception:  # best effort: the views work without it
            pass

    if background:
        threading.Thread(target=run, daemon=True).start()
    else:
        run()


def _prune(w: Work, entries: list[dict], keep: int) -> None:
    for e in entries[:-keep]:
        if e.get("files"):
            for f in e["files"]:
                (w / f).unlink(missing_ok=True)
            e["files"] = []
            e["pruned"] = True


def version_file(w: Work, vid: str, n: int, vertical: bool = False) -> Path | None:
    """The kept file of one version, or None (unknown, pruned, or not this project's)."""
    if not VIDEO_ID.fullmatch(vid):
        return None
    for e in load(w)["videos"].get(vid) or []:
        if e.get("v") == n:
            for f in e.get("files") or []:
                p = (w / f).resolve()
                if hdir(w).resolve() not in p.parents:
                    return None
                if p.stem.endswith("-9x16") == vertical and p.exists():
                    return p
    return None


# ----------------------------------------------------------------------------- events and live


def event(w: Work, kind: str, **fields: Any) -> None:
    try:
        p = hdir(w) / "events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with _lock, open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": now(), "event": kind, **fields}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def events(w: Work, limit: int = 200) -> list[dict]:
    p = hdir(w) / "events.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
            if isinstance(e, dict):
                out.append(e)
        except ValueError:
            continue
    return out


def read_live(w: Work) -> dict:
    try:
        d = read_json(hdir(w) / "live.json")
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _write_live(w: Work, live: dict) -> None:
    try:
        write_json(hdir(w) / "live.json", live)
    except OSError:
        pass


def _last_seconds(w: Work, step: str) -> float | None:
    try:
        return float(read_json(w / "metrics" / f"{step}.json")["wall_seconds"])
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


class Make:
    """The live record of one `studio make`, kept in history/live.json while it runs."""

    def __init__(self, w: Work, order: list[str], reason: str | None):
        self.w = w
        self.live = {
            "make": {
                "id": time.strftime("%Y%m%d-%H%M%S"),
                "pid": os.getpid(),
                "status": "running",
                "started": now(),
                "started_ts": time.time(),
                "reason": reason or "",
                "order": list(order),
                "current": None,
                "step_started_ts": None,
                "visited": [],
                "ran": [],
                "est": {s: t for s in order if (t := _last_seconds(w, s)) is not None},
            }
        }
        _write_live(w, self.live)
        event(w, "make-start", make=self.m["id"], reason=reason or "", steps=list(order))

    @property
    def m(self) -> dict:
        return self.live["make"]

    def step_start(self, step: str) -> None:
        self.m["current"], self.m["step_started_ts"] = step, time.time()
        _write_live(self.w, self.live)

    def step_end(self, step: str, ran: bool, seconds: float | None = None) -> None:
        self.m["visited"].append(step)
        if ran:
            self.m["ran"].append(step)
            event(self.w, "step-done", make=self.m["id"], step=step, seconds=seconds)
        self.m["current"], self.m["step_started_ts"] = None, None
        _write_live(self.w, self.live)

    def finish(self, status: str, error: str | None = None) -> None:
        self.m.update(status=status, finished=now(), current=self.m.get("current"))
        if error:
            self.m["error"] = error[:500]
        _write_live(self.w, self.live)
        event(
            self.w,
            f"make-{status}",
            make=self.m["id"],
            ran=self.m["ran"],
            **({"error": error[:500]} if error else {}),
        )


@contextmanager
def recording(w: Work, order: list[str], reason: str | None) -> Iterator[Make]:
    mk = Make(w, order, reason)
    try:
        yield mk
    except BaseException as e:
        mk.finish("failed" if not isinstance(e, KeyboardInterrupt) else "stopped", str(e) or type(e).__name__)
        raise
    else:
        mk.finish("done")


def _alive(pid: object) -> bool:
    """The make's process is still running: alive, and a studio process (after a crash or a
    restart its pid may belong to something else by now)."""
    from .platforms import command_line, pid_alive

    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and pid_alive(pid)):
        return False
    if pid == os.getpid():
        return True
    cmd = command_line(pid)
    return not cmd or "studio" in cmd  # unreadable: trust the pid


def live_state(w: Work) -> dict:
    """What's happening in this project now: the make (if one is running), and per video
    whether it's being made, waiting its turn, or idle."""
    live = read_live(w)
    m = dict(live.get("make") or {})
    if m.get("status") == "running" and not _alive(m.get("pid")):
        m["status"] = "stopped"  # the make died without saying so (killed, machine slept and restarted)
    running = m.get("status") == "running"
    cur = m.get("current") if running else None
    order = m.get("order") or []
    state = {}
    remaining = [s for s in order if s not in (m.get("visited") or [])]
    for v in videos(w):
        steps = MAIN_STEPS if v["kind"] == "long" else CLIP_STEPS
        if cur and cur in steps:
            state[v["id"]] = {"state": "making", "step": cur}
        elif running and any(s in steps for s in remaining):
            state[v["id"]] = {"state": "queued", "step": next(s for s in remaining if s in steps)}
        else:
            state[v["id"]] = {"state": "idle"}
    if running and cur:
        el = time.time() - float(m.get("step_started_ts") or time.time())
        m["step_elapsed"] = round(el, 1)
        est = (m.get("est") or {}).get(cur)
        if est:
            m["step_estimate"] = est
    if running:
        m["elapsed"] = round(time.time() - float(m.get("started_ts") or time.time()), 1)
    return {"make": m or None, "videos": state}


def project(w: Work) -> dict:
    """Everything the project view shows: the videos, each with its versions and live state."""
    doc = load(w)
    live = live_state(w)
    vids = []
    for v in videos(w):
        vers = [dict(e) for e in doc["videos"].get(v["id"]) or []]
        for e in vers:
            e.pop("fp", None)
        vids.append({**v, "versions": vers, "live": live["videos"].get(v["id"], {"state": "idle"})})
    known = {v["id"] for v in vids}
    for vid, vers in doc["videos"].items():  # videos since dropped from the plan keep their history
        if vid not in known and vers:
            vids.append(
                {
                    "id": vid,
                    "kind": "long" if vid == "main" else "clip",
                    "title": vid.removeprefix("clip-"),
                    "files": [],
                    "exists": False,
                    "gone": True,
                    "versions": [{k: x for k, x in e.items() if k != "fp"} for e in vers],
                    "live": {"state": "idle"},
                }
            )
    return {
        "name": w.name,
        "videos": vids,
        "make": live["make"],
        "events": [e for e in events(w, 60) if e.get("event") != "version"][-30:],
    }


def summary_line(w: Work) -> str:
    p = project(w)
    n = len(p["videos"])
    vers = sum(len(v["versions"]) for v in p["videos"])
    m = p["make"] or {}
    now_ = f", making now ({m.get('current') or 'starting'})" if m.get("status") == "running" else ""
    return f"{n} video{'s' * (n != 1)}, {vers} version{'s' * (vers != 1)} in history{now_}"


def all_projects(root: Path) -> list[dict]:
    """Every project under the studio root, newest activity first, for the studio-wide view."""
    out = []
    for src in sorted(Path(root).glob("*/source.json")):
        w = Work(src.parent)
        try:
            p = project(w)
        except Exception as e:  # one broken folder never hides the rest
            out.append({"name": w.name, "error": str(e)[:200], "videos": [], "make": None, "at": 0})
            continue
        at = 0.0
        for f in (hdir(w) / "live.json", hdir(w) / "versions.json", w / "review" / "requests.json", src):
            try:
                at = max(at, f.stat().st_mtime)
            except OSError:
                continue
        p.pop("events", None)
        p["at"] = at
        out.append(p)
    out.sort(key=lambda p: ((p.get("make") or {}).get("status") != "running", -p["at"]))
    return out
