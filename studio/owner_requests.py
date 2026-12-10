"""The owner's comments while reviewing ("Tell Claude what to change"): review/requests.json.

    {"version": 1, "requests": [
      {"id": "a1b2c3d4", "at": "2026-01-01T12:00:00+0000", "text": "At 4:45: cut the joke",
       "item": "clip:c1-hook", "label": "Clip c1-hook", "video_t": 285.6, "clip_t": 3.2,
       "status": "new" | "picked_up" | "done", "reply": "Cut it; the clip is 2 s shorter",
       "picked_at": "...", "done_at": "...", "dispatched_at": "..."}
    ]}

A comment is about something (item): the video at a moment ("video", with video_t), a clip
("clip:<name>", with clip_t into the clip), a thumbnail ("thumb:<file>"), a title ("title:<n>"),
a chapter ("chapter:<n>"), the description, a post, a privacy decision ("flag:<id>"), an editorial
cut ("cut:<n>"), or a card on the page. Its status goes new -> picked_up (an agent is on it) ->
done (with a reply saying what changed). The review page adds comments; `studio review <workdir>
--summary` lists the new ones, `--picked-up` and `--done ID --reply TEXT` move them on. The review
server can run the owner's own command when new comments are saved (review_on_comment in the
studio config; dispatched_at records it), so they reach an agent without anyone relaying them.
Nothing here sends anything anywhere by itself: the file is the hand-off.
"""

from __future__ import annotations

import contextlib
import math
import os
import secrets
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # not on Windows: one process at a time is all it gets there
    fcntl = None

from .workdir import Work, read_json, write_json

MAX_TEXT = 4000
MAX_REPLY = 2000
STATES = ("new", "picked_up", "done")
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
        "status": "picked_up"
        if r.get("status") == "handled"
        else r.get("status")
        if r.get("status") in STATES
        else "new",
    }
    for k in ("video_t", "clip_t"):
        t = r.get(k)
        if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) and 0 <= t < 1e7:
            out[k] = round(float(t), 2)
    if isinstance(r.get("reply"), str) and r["reply"].strip():
        out["reply"] = r["reply"].strip()[:MAX_REPLY]
    for k in ("picked_at", "done_at", "dispatched_at"):
        if isinstance(r.get(k), str) and r[k]:
            out[k] = r[k][:40]
    return out


def _items(doc: object) -> list[dict]:
    raw = doc.get("requests") if isinstance(doc, dict) else None
    return [r for r in (_clean_one(x) for x in raw or []) if r]


def load(w: Work) -> list[dict]:
    try:
        return _items(read_json(path(w), {}))
    except ValueError:
        return []


@contextlib.contextmanager
def _writing(w: Work):
    """One writer at a time, across threads (the server) and processes (the server and the CLI)."""
    p = path(w)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _lock, open(p.with_suffix(".lock"), "a") as fh:
        if fcntl:
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_UN)


def _load_for_write(w: Work) -> list[dict]:
    """Like load, but a file that can't be read (or isn't shaped like requests) is kept aside, not overwritten."""
    try:
        doc = read_json(path(w), {})
        if doc == {} or (isinstance(doc, dict) and isinstance(doc.get("requests"), list)):
            return _items(doc)
    except ValueError:
        pass
    aside = path(w).with_name(
        f"requests.unreadable-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.json"
    )
    with contextlib.suppress(OSError):
        os.replace(path(w), aside)
    return []


def _save(w: Work, items: list[dict]) -> None:
    if len(items) > MAX_KEEP:  # drop the oldest finished ones first
        handled = [i for i, r in enumerate(items) if r["status"] == "done"]
        drop = set(handled[: len(items) - MAX_KEEP])
        items = [r for i, r in enumerate(items) if i not in drop][-MAX_KEEP:]
    write_json(path(w), {"version": 1, "requests": items})


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def add(w: Work, raw: object) -> dict | None:
    """Save one request from the page. Returns it, or None if it has no text."""
    raw = {
        k: v
        for k, v in (raw if isinstance(raw, dict) else {}).items()
        if k not in ("reply", "picked_at", "done_at", "dispatched_at")
    }
    r = _clean_one({**raw, "status": "new"})
    if not r:
        return None
    r["id"] = secrets.token_hex(4)
    r["at"] = _now()
    with _writing(w):
        items = _load_for_write(w)
        items.append(r)
        _save(w, items)
    return r


def open_requests(w: Work) -> list[dict]:
    return [r for r in load(w) if r["status"] == "new"]


def _update(w: Work, ids: list[str] | None, fn) -> int:
    want = None if ids is None else set(ids)
    with _writing(w):
        items = _load_for_write(w)
        n = 0
        for r in items:
            if (want is None or r["id"] in want) and fn(r):
                n += 1
        if n:
            _save(w, items)
    return n


def mark_handled(w: Work, ids: list[str] | None = None) -> int:
    """Mark these requests picked up (every new one when ids is None). Returns how many changed."""

    def pick(r: dict) -> bool:
        if r["status"] != "new":
            return False
        r["status"], r["picked_at"] = "picked_up", _now()
        return True

    return _update(w, ids, pick)


mark_picked_up = mark_handled


def mark_done(w: Work, ids: list[str], reply: str) -> int:
    """Mark these requests done, with what changed. Returns how many changed."""
    reply = (reply or "").strip()[:MAX_REPLY]

    def finish(r: dict) -> bool:
        r["status"], r["done_at"] = "done", _now()
        if reply:
            r["reply"] = reply
        r.setdefault("picked_at", r["done_at"])
        return True

    return _update(w, ids, finish)


def mark_dispatched(w: Work, ids: list[str]) -> int:
    """Note that the owner's comment command was run for these (so it runs once per comment)."""

    def note(r: dict) -> bool:
        if r.get("dispatched_at") and _age(r["dispatched_at"]) <= STALE_DISPATCH_S:
            return False
        r["dispatched_at"] = _now()
        return True

    return _update(w, ids, note)


def clear_dispatched(w: Work, ids: list[str]) -> int:
    """Hand these back (the command for them failed), so they are dispatched again."""

    def clear(r: dict) -> bool:
        return r.pop("dispatched_at", None) is not None

    return _update(w, ids, clear)


# A comment handed to the command that nobody picked up in this long is handed over again: the
# command may have failed after its server stopped (and with it the watcher that hands back).
STALE_DISPATCH_S = 15 * 60


def _age(ts: str) -> float:
    import datetime

    try:
        return time.time() - datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return math.inf


def undispatched(w: Work) -> list[dict]:
    return [
        r
        for r in load(w)
        if r["status"] == "new"
        and (not r.get("dispatched_at") or _age(r["dispatched_at"]) > STALE_DISPATCH_S)
    ]


def remove(w: Work, ids: list[str], only_new: bool = False) -> int:
    """Delete these requests (e.g. a test comment). Returns how many were removed.

    only_new: leave any an agent already picked up (checked under the write lock)."""
    want = set(ids)
    with _writing(w):
        items = _load_for_write(w)
        kept = [r for r in items if r["id"] not in want or (only_new and r["status"] != "new")]
        n = len(items) - len(kept)
        if n:
            _save(w, kept)
            gone = {r["id"] for r in items} - {r["id"] for r in kept}
            _note_removed(w, sorted(gone))
    return n


def _note_removed(w: Work, ids: list[str]) -> None:
    """Comments removed on purpose (taken back, or a test), as opposed to old finished ones dropped
    to keep the file small: the taste dataset forgets only these."""
    p = w / "review" / "removed-requests.json"
    old = read_json(p, []) if p.exists() else []
    keep = [i for i in old if isinstance(i, str) and i not in ids][-(MAX_KEEP * 2) :] + ids
    write_json(p, keep)
    os.chmod(p, 0o600)


def removed(w: Work) -> set[str]:
    p = w / "review" / "removed-requests.json"
    doc = read_json(p, []) if p.exists() else []
    return {i for i in doc if isinstance(i, str)} if isinstance(doc, list) else set()
