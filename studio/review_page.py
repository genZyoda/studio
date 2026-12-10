"""The review page: everything a finished video needs from its owner, on one local page.

`build(w)` gathers what's on disk (the rendered video, its chapters and captions, the candidate
edits, clips, thumbnails, upload kit, privacy flags, checks and run metrics) into one model;
`open_items` says what still needs the owner; `page_html` turns the model into a self-contained
HTML page (inline CSS and script, no network). `studio review` serves it fresh on every load so
its buttons save to review/decisions.json; `studio make` also writes it to review/index.html,
which opens as a plain file read-only.
"""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import sys
from pathlib import Path

from . import decisions, owner_requests, planning, privacy_groups, stills
from .timeline import fmt_clock, map_range, segments, words_from_whisper
from .workdir import Work, read_json

OPEN_LINE = 14.0  # seconds of speech quoted for how an edit opens and ends


# ----------------------------------------------------------------------------- the model


def _srt_to_vtt(srt: str) -> str:
    body = re.sub(r"(\d\d:\d\d:\d\d),(\d\d\d)", r"\1.\2", srt.replace("\r\n", "\n"))
    return "WEBVTT\n\n" + body


def _chapters_vtt(chapters: list[dict], duration: float) -> str:
    def ts(t: float) -> str:
        t = max(0.0, t)
        h, rem = divmod(t, 3600)
        m, s = divmod(rem, 60)
        return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"

    out = ["WEBVTT", ""]
    for i, c in enumerate(chapters):
        end = chapters[i + 1]["t"] if i + 1 < len(chapters) else duration
        if end > c["t"]:
            out += [f"{ts(c['t'])} --> {ts(end)}", c["title"], ""]
    return "\n".join(out)


def _program_spans(plan: dict, duration: float) -> list[tuple[float, float]]:
    """Source seconds in the order the plan plays them (cards skipped)."""
    out: list[tuple[float, float]] = []
    for p in plan.get("program") or []:
        if isinstance(p, dict) and p.get("type", "source") == "source" and p.get("name"):
            out += planning.part_seconds(plan, p["name"], duration)
    return out


def _said(words, spans: list[tuple[float, float]], from_end: bool = False) -> str:
    """The first (or last) OPEN_LINE seconds of speech in these spans, as text."""
    seq = list(reversed(spans)) if from_end else spans
    picked: list[tuple[float, float]] = []
    left = OPEN_LINE
    for a, b in seq:
        take = min(left, b - a)
        picked.append((b - take, b) if from_end else (a, a + take))
        left -= take
        if left <= 0:
            break
    text = []
    for a, b in sorted(picked):
        text += [w.text for w in words if a <= (w.start + w.end) / 2 < b and not w.is_filler]
    s = " ".join(text).strip()
    return ("…" + s[-180:] if len(s) > 180 else s) if from_end else (s[:180] + "…" if len(s) > 180 else s)


def _edits(w: Work, words, duration: float, rendered: str | None, active: str) -> tuple[list, list]:
    names = decisions.candidates(w)
    plans = {}
    for n in names:
        try:
            plans[n] = read_json(w / "plan" / f"{n}.json")
        except (ValueError, FileNotFoundError):
            continue
    out = []
    for n, plan in plans.items():
        try:
            kept = planning.kept_seconds(plan, duration)
            order = _program_spans(plan, duration)
        except (KeyError, TypeError, ValueError):
            kept, order = [], []
        first = next((p for p in plan.get("program") or [] if isinstance(p, dict)), {})
        opener = f"Card: {first.get('text')}" if first.get("type") == "card" else ""
        out.append(
            {
                "name": n,
                "file": f"plan/{n}.json",
                "title": str(plan.get("title") or ""),
                "summary": str(plan.get("summary") or ""),
                "kept_s": round(planning.length(kept), 1),
                "parts": [
                    str(p.get("name"))
                    for p in plan.get("program") or []
                    if isinstance(p, dict) and p.get("name")
                ],
                "cuts": len(plan.get("cuts") or []),
                "opens": (opener + " · " if opener else "") + _said(words, order),
                "ends": _said(words, order, from_end=True),
                "clips": [
                    {"name": str(c.get("name") or ""), "hook": str(c.get("hook") or c.get("post") or "")}
                    for c in plan.get("clips") or []
                    if isinstance(c, dict)
                ],
                "rendered": n == rendered,
                "active": n == active,
            }
        )
    compares = []
    if len(out) > 1 and words:
        base = out[0]["name"]
        for e in out[1:]:
            try:
                c = planning.compare(plans[base], plans[e["name"]], duration, words)
            except (KeyError, TypeError, ValueError):
                continue
            compares.append(
                {
                    "a": base,
                    "b": e["name"],
                    "agreement": c["agreement"],
                    "kept_both": c["kept_both"],
                    "clips": c["clips"],
                    "clips_b_unmatched": c["clips_b_unmatched"],
                }
            )
    return out, compares


def _cut_at(tl: dict | None, src: float) -> float | None:
    """Where a cut sits in the finished video: just after the last kept moment before it."""
    if not tl:
        return None
    best = None
    for seg in segments(tl):
        if seg["src_end"] <= src + 0.05:
            p = seg["prog_start"] + seg["src_end"] - seg["src_start"]
            if best is None or seg["src_end"] > best[0]:
                best = (seg["src_end"], p)
    return round(best[1], 2) if best else 0.0


def _cuts(plan: dict, tl: dict | None) -> list[dict]:
    """The plan's editorial cuts, so the owner can bring any back."""
    out = []
    for i, c in enumerate(plan.get("cuts") or []):
        if not isinstance(c, dict):
            continue
        try:
            a, b = float(c["source_in"]), float(c["source_out"])
        except (KeyError, TypeError, ValueError):
            continue
        out.append(
            {
                "n": i,
                "source_in": round(a, 2),
                "source_out": round(b, 2),
                "seconds": round(b - a, 1),
                "kind": str(c.get("kind") or ""),
                "why": str(c.get("why") or ""),
                "prog": _cut_at(tl, a),
            }
        )
    return out


def _step_states(w: Work) -> list[str]:
    """Steps whose output is out of date with the plan and decisions (what `make` would redo)."""
    from . import steps

    stale = []
    for name in steps.ORDER:
        try:
            st, _ = steps.state(w, name)
        except (Exception, SystemExit):  # noqa: BLE001  (a missing tool or file: unknown, not stale)
            continue
        if st in ("stale", "todo") and w.done_file(name).exists():
            stale.append(name)
    return stale


def _metrics(w: Work) -> dict:
    from . import steps

    rows = []
    for name in steps.ORDER:
        m = read_json(w / "metrics" / f"{name}.json", {})
        if not m:
            continue
        wall = m.get("process_wall_seconds", m.get("wall_seconds"))
        peaks = [m.get(k) for k in ("process_peak_footprint_mb", "peak_tool_footprint_mb") if m.get(k)]
        rows.append({"step": name, "seconds": wall, "peak_mb": max(peaks) if peaks else None})
    total = round(sum(r["seconds"] or 0 for r in rows), 1)
    return {"steps": rows, "total_seconds": total}


def build(w: Work, with_states: bool = True) -> dict:
    dec = decisions.load(w)
    try:
        duration = float(w.source["duration"])
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        duration = 0.0
    tl_path = w / "cut" / "timeline.json"
    tl = read_json(tl_path) if tl_path.exists() else None
    words_path = w / "transcript" / "words.json"
    words = words_from_whisper(read_json(words_path)) if words_path.exists() else []
    plan = w.plan
    active = w.plan_name
    rendered = decisions.rendered_plan(w)

    # The finished video: what the last render actually wrote.
    done = read_json(w.done_file("render"), {}) if w.done_file("render").exists() else {}
    out_rel = (done.get("outputs") or [None])[0]
    if not out_rel:
        out_rel = f"out/{(plan.get('output') or {}).get('file', 'video.mp4')}"
    video_path = w / out_rel
    srt = video_path.with_suffix(".srt")
    kit_doc = read_json(w / "kit" / "kit.json", {})
    if kit_doc.get("chapters") is not None:
        chapters = kit_doc["chapters"]
    elif tl:
        from .steps.kit import chapters as kit_chapters

        try:
            chapters = [{"t": round(p, 2), "title": t} for p, t in kit_chapters(w, tl)]
        except (KeyError, TypeError, ValueError):
            chapters = []
    else:
        chapters = []
    vdur = float(tl["duration"]) if tl else 0.0
    video = {
        "file": out_rel,
        "path": str(video_path),
        "exists": video_path.exists(),
        "duration": vdur,
        "captions_vtt": _srt_to_vtt(srt.read_text()) if srt.exists() else "",
        "chapters": chapters,
        "chapters_vtt": _chapters_vtt(chapters, vdur) if chapters and vdur else "",
    }

    # Checks, placed on the finished video.
    checks = []
    for c in decisions.checks(w):
        spans = map_range(tl, c["source_in"], c["source_out"]) if tl else []
        checks.append({**c, "spans": [[round(a, 2), round(b, 2)] for a, b in spans]})

    edits, compares = _edits(w, words, duration, rendered, active)

    # Clips: every clip in the rendering plan, with what was cut for it.
    from .steps.clips import c_name

    cut = {c["name"]: c for c in read_json(w / "clips" / "clips.json", {"clips": []}).get("clips", [])}
    clips = []
    for i, c in enumerate(plan.get("clips") or []):
        if not isinstance(c, dict):
            continue
        name = c_name(c, i)
        made = cut.get(name)
        files = {}
        for shape in ("16x9", "9x16"):
            f = f"{name}-{shape}.mp4"
            if (w / "clips" / f).exists():
                files[shape] = f"clips/{f}"
            elif (w / "clips" / "dropped" / f).exists():
                files[shape] = f"clips/dropped/{f}"
        clips.append(
            {
                "name": name,
                "seconds": (made or {}).get("seconds")
                or round(float(c.get("source_out", 0)) - float(c.get("source_in", 0)), 1),
                "post": str(c.get("post") or ""),
                "hook": str(c.get("hook") or ""),
                "why": str(c.get("why") or ""),
                "files": files,
                "program_in": (made or {}).get("program_in"),
            }
        )

    thumbs = read_json(w / "thumbs" / "thumbnails.json", {"thumbnails": []}).get("thumbnails", [])
    why = {
        str(t.get("text") or ""): str(t.get("why") or "")
        for t in plan.get("thumbnails") or []
        if isinstance(t, dict)
    }
    thumbnails = [
        {
            "file": t["file"],
            "text": t.get("text") or "",
            "program_time": t.get("program_time"),
            "why": why.get(t.get("text") or "", ""),
        }
        for t in thumbs
        if (w / "thumbs" / t["file"]).exists()
    ]

    yt = plan.get("youtube") or {}
    kit = {
        "titles": kit_doc.get("titles", list(yt.get("titles") or [])),
        "description": kit_doc.get("description", str(yt.get("description") or "").strip()),
        "chapters_text": "\n".join(f"{fmt_clock(c['t'])} {c['title']}" for c in chapters),
        "tags": kit_doc.get("tags", list(yt.get("tags") or [])),
        "posts": kit_doc.get(
            "posts", [t if isinstance(t, str) else t.get("text", "") for t in plan.get("tweets") or []]
        ),
        "file": "kit/upload-kit.md" if (w / "kit" / "upload-kit.md").exists() else None,
    }

    privacy = None
    if (w / "privacy" / "flags.json").exists():
        from .report import report_data

        privacy = report_data(w)
        privacy["screen_exists"] = Path(w.source["screen"]).exists()
        privacy["screen_rel"] = None
    groups = []
    flag_group: dict[str, str] = {}
    if privacy is not None or privacy_groups.agent_flags(w):
        for g in privacy_groups.groups(w, tl, dec, with_terms=True):
            g = dict(g)
            for fid in g["flags"]:
                flag_group[fid] = g["id"]
            sights = g.pop("sightings")
            g["sightings"] = [
                {k: s_[k] for k in ("t0", "t1", "box", "prog") if k in s_} for s_ in sights[:60]
            ]
            g["more"] = max(0, len(sights) - 60)
            g.pop("regions", None)
            g.pop("flags", None)
            groups.append(g)

    outputs = [str(video_path)] if video_path.exists() else []
    outputs += [str(p) for p in (srt, w / "kit" / "upload-kit.md", w / "kit" / "thumbnail.jpg") if p.exists()]
    if (w / "clips").exists():
        outputs.append(str(w / "clips"))

    m = {
        "name": w.name,
        "title": str(plan.get("title") or w.name),
        "workdir": str(w.path),
        "review_cmd": f"studio review {_shell(w.path)}",
        "make_cmd": f"studio make {_shell(w.path)}",
        "duration": duration,
        "active_plan": active,
        "rendered_plan": rendered,
        "stale": _step_states(w) if with_states else [],
        "video": video,
        "checks": checks,
        "edits": edits,
        "compares": compares,
        "clips": clips,
        "thumbnails": thumbnails,
        "kit": kit,
        "privacy": privacy,
        "privacy_mode": privacy_groups.mode(w),
        "groups": groups,
        "flag_group": flag_group,
        "screen_size": list(w.source.get("screen_size") or []) if (w / "source.json").exists() else [],
        "cuts": _cuts(plan, tl),
        "metrics": _metrics(w),
        "outputs": outputs,
        "decisions": dec,
        "requests": owner_requests.load(w),
        "project": _project(w),
    }
    stills.attach(w, m)  # the frame stills already cut (studio review and make cut the rest)
    return m


def _project(w: Work) -> dict | None:
    """Every video in this project with its versions and what's being made (studio.history)."""
    try:
        from . import history

        return history.project(w)
    except Exception:  # the page still shows the rest
        return None


def _shell(p: Path) -> str:
    s = str(p)
    home = str(Path.home())
    if s.startswith(home + os.sep):
        s = "~" + s[len(home) :]
    return s if re.fullmatch(r"[~\w./-]+", s) else "'" + s.replace("'", "'\\''") + "'"


# ----------------------------------------------------------------------------- what needs the owner


def open_items(m: dict, dec: dict | None = None) -> list[dict]:
    """The open decisions and checks (the page's "Needs you" list, same rules as its script)."""
    dec = m["decisions"] if dec is None else dec
    items = []
    chosen_groups = dec.get("flags") or {}
    for g in m.get("groups") or []:
        if (
            g.get("in_cut", True)
            and g.get("decision") is None
            and not g.get("implicit")
            and g["id"] not in chosen_groups
        ):
            items.append({"kind": "flag", "label": g["title"]})
    done_checks = dec.get("checks") or {}
    for c in m["checks"]:
        if c["id"] not in done_checks:
            items.append({"kind": c["kind"], "label": c["note"]})
    names = {e["name"] for e in m["edits"]}
    if len(names) > 1 and dec.get("edit") not in names:
        items.append({"kind": "edit", "label": "Pick the edit to ship"})
    if len(m["thumbnails"]) > 1:
        t = dec.get("thumbnail") or {}
        if not any(x["file"] == t.get("file") and x["text"] == t.get("text") for x in m["thumbnails"]):
            items.append({"kind": "thumbnail", "label": "Pick a thumbnail"})
    return items


KIND_WORDS = {
    "flag": "privacy flag",
    "privacy-flags": "privacy flags",
    "privacy": "privacy check",
    "listen": "listen",
    "check": "check before posting",
    "edit": "which edit",
    "thumbnail": "which thumbnail",
}


def summary(w: Work, m: dict | None = None) -> str:
    """The short status an agent can paste as its whole message."""
    m = build(w) if m is None else m
    items = open_items(m)
    if items:
        counts: dict[str, int] = {}
        for it in items:
            counts[KIND_WORDS[it["kind"]]] = counts.get(KIND_WORDS[it["kind"]], 0) + 1
        parts = [f"{n} × {k}" if n > 1 else k for k, n in counts.items()]
        head = f"{len(items)} {'thing needs' if len(items) == 1 else 'things need'} you: {', '.join(parts)}."
    else:
        head = "Nothing needs you: every decision is made."
    lines = [head, f"Review: {m['review_cmd']}"]
    if m["video"]["exists"]:
        lines.append(f"Video: {m['video']['path']}")
    if m["stale"]:
        lines.append(f"Decisions not rendered yet: {m['make_cmd']}")
    reqs = m.get("requests") or []
    new = [r for r in reqs if r["status"] == "new"]
    working = [r for r in reqs if r["status"] == "picked_up"]
    if new:
        lines.append(f"\n{len(new)} new {'comment' if len(new) == 1 else 'comments'} from the review page:")
        for r in new:
            where = " · ".join(
                x
                for x in (
                    fmt_clock(r["video_t"]) if r.get("video_t") is not None else "",
                    f"{r['clip_t']:.1f} s into the clip" if r.get("clip_t") is not None else "",
                    r["label"],
                )
                if x
            )
            lines.append(f"- {r['id']} {'[' + where + '] ' if where else ''}{r['text']}")
        ids = " ".join(shlex.quote(r["id"]) for r in new if r["id"])
        lines.append(f"Once you've picked them up: studio review {_shell(w.path)} --picked-up {ids or 'all'}")
        lines.append(f"When each is done: studio review {_shell(w.path)} --done <id> --reply 'what changed'")
    if working:
        lines.append(
            f"{len(working)} comment{' is' if len(working) == 1 else 's are'} picked up and not done yet."
        )
    return "\n".join(lines)


def write_static(w: Work, m: dict | None = None) -> Path:
    """review/index.html: the page as a plain file (read-only)."""
    m = build(w) if m is None else m
    stills.attach(w, m, make=True)
    out = w / "review" / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page_html(m, nonce=""))
    return out


def try_write_static(w: Work) -> tuple[Path | None, dict | None]:
    try:
        m = build(w)
        return write_static(w, m), m
    except Exception as e:  # noqa: BLE001  (the page must never fail a finished make)
        print(f"[studio] review page: could not write it ({type(e).__name__}: {e})", file=sys.stderr)
        return None, None


# ----------------------------------------------------------------------------- the page


def page_html(m: dict, nonce: str = "") -> str:
    # Raw JSON inside <script type="application/json">: escape "<" so nothing can close the tag.
    payload = json.dumps(m).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return (
        PAGE.replace("__TITLE__", html.escape(f"Review · {m['title']}"))
        .replace("__NONCE__", html.escape(nonce))
        .replace("__DATA__", payload)
    )


PAGE = Path(__file__).with_name("review_page.html").read_text()
