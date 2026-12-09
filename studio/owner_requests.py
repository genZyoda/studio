"""What the owner asks for while reviewing ("Tell Claude what to change"): review/requests.json.

    {"version": 1, "requests": [
      {"id": "a1b2c3d4", "at": "2026-01-01T12:00:00+0000", "text": "At 4:45: cut the joke",
       "item": "check:c1a2b3c4d5e", "label": "Listen: is the number right?", "video_t": 285.6,
       "status": "new"}
    ]}

The review page adds them; `studio review <workdir> --summary` lists the new ones for the agent,
and `studio review <workdir> --handled` marks them handled once the agent has picked them up.
Nothing here sends anything anywhere: the file is the hand-off.
"""

from __future__ import annotations

import math
import secrets
import threading
import time
from pathlib import Path

from .workdir import Work, read_json, write_json

MAX_TEXT = 4000
MAX_KEEP = 1000
_lock = threading.Lock()


def path(w: Work) -> Path:
    return w / "review" / "requests.json"


def _clean_one(r: object) -> dict | None:
    if not isinstance(r, dict) or not isinstance(r.get("text"), str) or not r["text"].strip():
        return None
    out = {
        "id": str(r.get("id") or "")[:16],
        "at": str(r.get("at") or "")[:40],
        "text": r["text"].strip()[:MAX_TEXT],
        "item": str(r.get("item") or "")[:200],
        "label": str(r.get("label") or "")[:300],
        "video_t": None,
        "status": "handled" if r.get("status") == "handled" else "new",
    }
    t = r.get("video_t")
    if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) and t >= 0:
        out["video_t"] = round(float(t), 2)
    return out


def load(w: Work) -> list[dict]:
    try:
        doc = read_json(path(w), {})
    except ValueError:
        return []
    raw = doc.get("requests") if isinstance(doc, dict) else None
    return [r for r in (_clean_one(x) for x in raw or []) if r]


def _save(w: Work, items: list[dict]) -> None:
    if len(items) > MAX_KEEP:  # drop the oldest handled ones first
        handled = [i for i, r in enumerate(items) if r["status"] == "handled"]
        drop = set(handled[: len(items) - MAX_KEEP])
        items = [r for i, r in enumerate(items) if i not in drop][-MAX_KEEP:]
    write_json(path(w), {"version": 1, "requests": items})


def add(w: Work, raw: object) -> dict | None:
    """Save one request from the page. Returns it, or None if it has no text."""
    r = _clean_one({**(raw if isinstance(raw, dict) else {}), "status": "new"})
    if not r:
        return None
    r["id"] = secrets.token_hex(4)
    r["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with _lock:
        items = load(w)
        items.append(r)
        _save(w, items)
    return r


def open_requests(w: Work) -> list[dict]:
    return [r for r in load(w) if r["status"] == "new"]


def mark_handled(w: Work) -> int:
    with _lock:
        items = load(w)
        n = sum(r["status"] == "new" for r in items)
        for r in items:
            r["status"] = "handled"
        if n:
            _save(w, items)
    return n
