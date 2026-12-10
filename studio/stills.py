"""Frame stills for the review page: one picture per chapter, check and clip, cut from the files on
this machine with ffmpeg and cached in review/stills/.

A still's file name hashes what it was cut from (the file's path, size and modification time) and
the moment, so a re-render gets new pictures and an unchanged video reuses the old ones. Stills
never leave the machine: the page loads them from the local review server, or as files next to
review/index.html.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .workdir import Work

FOLDER = ("review", "stills")
NAME = re.compile(r"[0-9a-f]{16}\.jpg")
WIDTH = 640


def folder(w: Work) -> Path:
    return w.path.joinpath(*FOLDER)


def _id(src: Path, t: float) -> str | None:
    try:
        st = src.stat()
    except OSError:
        return None
    if not src.is_file() or st.st_size == 0:
        return None
    raw = f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|{t:.2f}|{WIDTH}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16] + ".jpg"


def _at(spans: list, fallback: float | None) -> float | None:
    if spans:
        a, b = spans[0]
        return a + min(1.0, max(0.0, (b - a) / 2))
    return fallback


def wanted(w: Work, m: dict) -> dict[str, tuple[Path, float]]:
    """What the page would like a picture of: key -> (file to cut it from, seconds into it)."""
    out: dict[str, tuple[Path, float]] = {}
    video = Path(m["video"]["path"])
    vdur = float(m["video"].get("duration") or 0)

    def clamp(t: float) -> float:
        t = max(0.0, t)
        return min(t, vdur - 0.5) if vdur > 1 else t

    if m["video"].get("exists"):
        for i, c in enumerate(m["video"].get("chapters") or []):
            out[f"ch{i}"] = (video, clamp(float(c["t"]) + 1.5))
        for c in m.get("checks") or []:
            t = _at(c.get("spans") or [], None)
            if t is not None:
                out[f"ck:{c['id']}"] = (video, clamp(t))
        priv = m.get("privacy") or {}
        first = next(
            (
                f
                for f in priv.get("flags") or []
                if f.get("severity") == "review"
                and f.get("in_cut") is not False
                and f.get("prog") is not None
            ),
            None,
        )
        if first:
            out["pf"] = (video, clamp(float(first["prog"]) + 0.4))
    # A check that isn't in this cut: show the moment in the original recording.
    screen = Path(str(w.source.get("screen") or "")) if (w / "source.json").exists() else None
    for c in m.get("checks") or []:
        if f"ck:{c['id']}" not in out and screen and screen.is_file():
            out[f"ck:{c['id']}"] = (screen, max(0.0, float(c["source_in"]) + 0.5))
    if screen and screen.is_file():
        # A privacy decision: the recording itself at a sighting in the cut, so the page can draw
        # the flagged box over it in the recording's own pixels.
        for g in m.get("groups") or []:
            sights = g.get("sightings") or []
            s_ = next((x for x in sights if x.get("prog") is not None), sights[0] if sights else None)
            if s_:
                t = float(s_["t0"]) + min(0.5, max(0.0, (float(s_["t1"]) - float(s_["t0"])) / 2))
                out[f"fg:{g['id']}"] = (screen, t)
        for c in m.get("cuts") or []:
            out[f"cut:{c['n']}"] = (screen, float(c["source_in"]) + min(2.0, float(c["seconds"]) / 3))
    for c in m.get("clips") or []:
        for shape, rel in (c.get("files") or {}).items():
            secs = float(c.get("seconds") or 3)
            out[f"cl:{c['name']}:{shape}"] = (w / rel, min(1.5, max(0.0, secs / 3)))
    return out


def _cut(src: Path, t: float, dest: Path) -> bool:
    from . import config

    try:
        ffmpeg = config.tools().ffmpeg
    except SystemExit:
        return False
    # a temp name of its own: two page loads may cut the same still at once
    tmp = dest.with_name(f"{dest.stem}.{os.getpid()}-{threading.get_ident()}.part.jpg")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(src)]
    cmd += ["-frames:v", "1", "-vf", f"scale={WIDTH}:-2", "-q:v", "4", str(tmp)]
    try:
        ok = subprocess.run(cmd, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if ok and tmp.exists() and tmp.stat().st_size > 0:
        tmp.replace(dest)
        return True
    tmp.unlink(missing_ok=True)
    return False


def attach(w: Work, m: dict, make: bool = False) -> dict[str, str]:
    """Set m["stills"] to {key: path in the work folder} for every still on disk. With make, cut
    the missing ones first (in parallel) and remove stills nothing asks for any more."""
    want = {k: (src, t, _id(src, t)) for k, (src, t) in wanted(w, m).items()}
    want = {k: v for k, v in want.items() if v[2]}
    d = folder(w)
    if make and want:
        todo = {v[2]: v for v in want.values() if not (d / v[2]).exists()}
        if todo:
            d.mkdir(parents=True, exist_ok=True)
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(lambda v: _cut(v[0], v[1], d / v[2]), todo.values()))
        keep = {v[2] for v in want.values()}
        for p in d.glob("*.jpg") if d.exists() else []:
            if NAME.fullmatch(p.name) and p.name not in keep:
                p.unlink(missing_ok=True)
    rel = "/".join(FOLDER)
    m["stills"] = {k: f"{rel}/{v[2]}" for k, v in want.items() if (d / v[2]).exists()}
    return m["stills"]
