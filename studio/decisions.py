"""The owner's review decisions: one file, review/decisions.json, written by `studio review`.

    {
      "version": 1,
      "edit": "auto",                                   # which plan/<name>.json renders
      "thumbnail": {"file": "thumb02.jpg", "text": "..."},
      "clips": {"teaser": "drop", "intro": "keep"},
      "checks": {"<check id>": "ok" | "fix" | "blurred"},
      "notes": {"<check id>": "what the owner wants changed"},
      "blurs": [{"check": "<id>", "t0": 360, "t1": 455, "x": 0, "y": 0, "w": 400, "h": 300}],
      "privacy": {"<flag id>": "blur" | "keep"},       # one sighting (the old per-flag choice)
      "flags": {"<group id>": "blur" | "keep"},         # one privacy decision (studio.privacy_groups)
      "updated_at": "2026-01-01T12:00:00+0000"
    }

Every key is optional, so an old work folder (no file at all) reads as "nothing decided yet".
`studio make` applies it: the chosen plan renders (Work.plan), dropped clips are not cut, the
chosen thumbnail goes in the upload kit, blur boxes join the plan's manual blurs, and the privacy
choices are mirrored to privacy/decisions.json, the file the render has always read (written only
when there is something to say, so an old work folder's render fingerprint doesn't change).

Checks are moments someone wants the owner to look at or listen to. A planner puts them in its
plan (`"checks": [...]`), and any agent can add them to review/notes.json:

    {"checks": [{"kind": "listen", "source_in": 640, "source_out": 652,
                 "note": "Is the number in this sentence right?", "by": "agent"}]}

kind is "listen" (hear it), "check" (look before posting) or "privacy" (something on screen that
may need a blur). Times are source seconds (seconds into the recording), so they survive re-cuts.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from .workdir import Work, is_plan_name, read_json, write_json

CHECK_KINDS = ("listen", "check", "privacy")
CHECK_STATES = ("ok", "fix", "blurred")
PRIVACY_STATES = ("blur", "keep")
CLIP_STATES = ("keep", "drop")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
CLIP_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,300}")  # what studio.steps.clips.c_name makes
FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,80}\.(jpg|jpeg|png)")
MAX_ITEMS = 5000
DEFAULT_CHECK_S = 6.0


def path(w: Work) -> Path:
    return w / "review" / "decisions.json"


def notes_path(w: Work) -> Path:
    return w / "review" / "notes.json"


def _num(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e7


def clean(raw: object) -> dict:
    """A decisions document with only well-formed entries (anything else is dropped)."""
    d = raw if isinstance(raw, dict) else {}
    out: dict = {"version": 1}
    if is_plan_name(d.get("edit")):
        out["edit"] = d["edit"]
    t = d.get("thumbnail")
    if isinstance(t, dict) and isinstance(t.get("file"), str) and FILE.fullmatch(t["file"]):
        out["thumbnail"] = {"file": t["file"], "text": str(t.get("text") or "")[:300]}

    def states(key: str, allowed: tuple[str, ...], names: re.Pattern = NAME) -> None:
        v = d.get(key)
        if isinstance(v, dict):
            kept = {
                str(k): s for k, s in list(v.items())[:MAX_ITEMS] if names.fullmatch(str(k)) and s in allowed
            }
            if kept:
                out[key] = kept

    states("clips", CLIP_STATES, CLIP_NAME)
    states("checks", CHECK_STATES)
    states("privacy", PRIVACY_STATES)
    states("flags", PRIVACY_STATES)
    notes = d.get("notes")
    if isinstance(notes, dict):
        kept_notes = {
            str(k): v.strip()[:1000]
            for k, v in list(notes.items())[:MAX_ITEMS]
            if NAME.fullmatch(str(k)) and isinstance(v, str) and v.strip()
        }
        if kept_notes:
            out["notes"] = kept_notes
    blurs = []
    for b in d.get("blurs") or [] if isinstance(d.get("blurs"), list) else []:
        if not isinstance(b, dict) or not all(_num(b.get(k)) for k in ("t0", "t1", "x", "y", "w", "h")):
            continue
        if b["t1"] <= b["t0"] or b["w"] < 4 or b["h"] < 4 or b["t0"] < 0:
            continue
        item = {k: round(float(b[k]), 2) for k in ("t0", "t1")}
        item.update({k: int(round(b[k])) for k in ("x", "y", "w", "h")})
        if isinstance(b.get("check"), str) and NAME.fullmatch(b["check"]):
            item = {"check": b["check"], **item}
        blurs.append(item)
    if blurs:
        out["blurs"] = blurs[:200]
    if isinstance(d.get("updated_at"), str):
        out["updated_at"] = d["updated_at"][:40]
    return out


def load(w: Work) -> dict:
    """review/decisions.json, with the privacy choices from privacy/decisions.json underneath
    (a work folder reviewed before the review page existed keeps its choices)."""
    try:
        doc = clean(json.loads(path(w).read_text()))
    except (FileNotFoundError, ValueError):
        doc = {"version": 1}
    try:
        legacy = json.loads((w / "privacy" / "decisions.json").read_text()).get("flags") or {}
    except (FileNotFoundError, ValueError, AttributeError):
        legacy = {}
    legacy = {str(k): v for k, v in legacy.items() if v in PRIVACY_STATES} if isinstance(legacy, dict) else {}
    if legacy:
        doc["privacy"] = {**legacy, **(doc.get("privacy") or {})}
    return doc


def save(w: Work, raw: object) -> dict:
    doc = clean(raw)
    doc["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_json(path(w), doc)
    sync_privacy(w, doc)
    return doc


def sync_privacy(w: Work, doc: dict | None = None) -> None:
    """Mirror the privacy choices to privacy/decisions.json, which the render reads."""
    doc = load(w) if doc is None else doc
    flags = doc.get("privacy") or {}
    groups = doc.get("flags") or {}
    mirror = w / "privacy" / "decisions.json"
    if not flags and not groups and not mirror.exists():
        return  # nothing decided: leave old work folders' render fingerprint alone
    want = {"version": 1, "flags": flags}
    if groups:
        want["groups"] = groups
    if read_json(mirror, {}) != want:
        write_json(mirror, want)


# ----------------------------------------------------------------------------- checks


def check_id(c: dict) -> str:
    key = f"{c.get('kind')}|{float(c['source_in']):.2f}|{float(c['source_out']):.2f}|{c.get('note', '')}"
    return "c" + hashlib.sha1(key.encode()).hexdigest()[:10]


def normalize_check(c: object, duration: float | None = None) -> tuple[dict | None, str | None]:
    """(check, None) or (None, why it was refused)."""
    if not isinstance(c, dict):
        return None, "must be an object"
    if c.get("kind") not in CHECK_KINDS:
        return None, f"kind is one of {', '.join(CHECK_KINDS)}"
    if not _num(c.get("source_in")):
        return None, "needs source_in (seconds into the recording)"
    a = float(c["source_in"])
    b = float(c["source_out"]) if _num(c.get("source_out")) else a + DEFAULT_CHECK_S
    if a < 0 or b <= a or (duration is not None and a >= duration):
        return None, f"[{a}, {b}] is not inside the recording"
    if duration is not None:
        b = min(b, duration)
    note = c.get("note")
    if not isinstance(note, str) or not note.strip():
        return None, "say what to look for (note)"
    out = {"kind": c["kind"], "source_in": round(a, 2), "source_out": round(b, 2), "note": note.strip()[:500]}
    if isinstance(c.get("by"), str) and c["by"].strip():
        out["by"] = c["by"].strip()[:40]
    box = c.get("box")
    if (
        isinstance(box, list)
        and len(box) == 4
        and all(_num(v) for v in box)
        and box[2] > box[0]
        and box[3] > box[1]
    ):
        out["box"] = [int(v) for v in box]
    out["id"] = c["id"] if isinstance(c.get("id"), str) and NAME.fullmatch(c["id"]) else check_id(out)
    return out, None


def checks(w: Work) -> list[dict]:
    """Every check for this work folder: the rendering plan's, then review/notes.json's."""
    try:
        duration = float(w.source["duration"])
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        duration = None
    raw = list(w.plan.get("checks") or [])
    try:
        notes = json.loads(notes_path(w).read_text())
    except (FileNotFoundError, ValueError):
        notes = {}
    raw += list(notes.get("checks") or []) if isinstance(notes, dict) else []
    out, seen = [], set()
    for c in raw:
        n, _why = normalize_check(c, duration)
        if n and n["id"] not in seen:
            seen.add(n["id"])
            out.append(n)
    return out


# ----------------------------------------------------------------------------- candidate plans


def candidates(w: Work) -> list[str]:
    """Candidate plans (plan/<name>.json), edit first."""
    pdir = w / "plan"
    names = sorted(p.stem for p in pdir.glob("*.json") if is_plan_name(p.stem)) if pdir.exists() else []
    return sorted(names, key=lambda n: (n != "edit", n))


def plan_hash(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:16]


def record_render(w: Work) -> None:
    """Note which plan the finished video was made from (the review page shows it)."""
    write_json(
        w / "review" / "rendered.json",
        {"plan": w.plan_name, "hash": plan_hash(w.plan), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
    )


def rendered_plan(w: Work) -> str | None:
    """Which plan the video in out/ came from. Before this was recorded only plan/edit.json
    could render, so a finished render without a record is edit's."""
    rec = read_json(w / "review" / "rendered.json", {})
    if is_plan_name(rec.get("plan")):
        return rec["plan"]
    return "edit" if w.done_file("render").exists() else None


def dropped_clips(w: Work) -> set[str]:
    return {k for k, v in (load(w).get("clips") or {}).items() if v == "drop"}


def chosen_thumbnail(w: Work, thumbs: list[dict]) -> dict | None:
    """The thumbnail picked on the review page, if it is still one of `thumbs` (a re-plan that
    changed the pictures makes the old pick lapse rather than point at another picture)."""
    t = load(w).get("thumbnail")
    if not t:
        return None
    return next(
        (x for x in thumbs if x.get("file") == t["file"] and (x.get("text") or "") == t["text"]), None
    )
