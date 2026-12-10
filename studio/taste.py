"""taste: the owner's editing taste, kept as a dataset in a database of their own.

Every review choice becomes a pair a model can learn from: what the agent proposed (a cut, a
privacy flag, a clip, a chapter, a title, a thumbnail...), with its time range, the transcript
around it and the agent's reason, and what the owner did with it (blur or keep, picked, a comment,
"bring it back"), plus the outcome (what changed, what the render did).

Where it lives: a Cloudflare D1 database in the owner's own account, named by `taste_db` in
~/.config/studio/config.toml (only the name, never an id or a token), written through `wrangler`
with the owner's existing sign-in (`taste_wrangler` names the binary when it isn't on PATH).
D1's Time Travel is the backup. Nothing is set up by default: with no `taste_db`, nothing is kept.

How it's written: review saves a comment or a decision → `sync` turns the work folder into rows,
queues only the rows that changed (`<studio root>/_taste/queue.jsonl`, owner-only) and flushes the
queue with one `wrangler d1 execute --file`. Offline, the queue simply waits for the next flush.
Ids are stable (video + the review page's item id), so a re-render or a re-sync upserts.

`studio taste export` runs one query against the database and writes standard chat fine-tuning
JSONL (`{"messages": [system, user, assistant]}`), owner-only, on this Mac.

The dataset holds the owner's words and what was on their screen: it never goes into a repository,
a log line, a run summary or anywhere public.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import config
from .workdir import Work, read_json

SCHEMA_VERSION = 1
DB_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
WRANGLER_TIMEOUT = 180
BATCH = 400  # rows per wrangler call

TABLES: dict[str, tuple[str, ...]] = {
    "videos": ("id", "name", "duration", "cut_seconds", "updated_at"),
    "proposals": (
        "id", "video_id", "kind", "item", "t0", "t1", "transcript", "proposal", "reason", "by", "updated_at",
    ),
    "decisions": (
        "id", "video_id", "proposal_id", "item", "source", "verdict", "comment", "video_t", "status", "at",
        "updated_at",
    ),
    "outcomes": ("id", "video_id", "proposal_id", "decision_id", "result", "at", "updated_at"),
}  # fmt: skip

# One file is one transaction on D1: references are checked when it commits, not per statement.
DEFER_FK = "PRAGMA defer_foreign_keys = true;"

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE IF NOT EXISTS videos (id TEXT PRIMARY KEY, name TEXT, duration REAL, cut_seconds REAL, "
    "updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, video_id TEXT NOT NULL REFERENCES videos(id), "
    "kind TEXT NOT NULL, item TEXT NOT NULL, t0 REAL, t1 REAL, transcript TEXT, proposal TEXT, reason TEXT, "
    "by TEXT, updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS decisions (id TEXT PRIMARY KEY, video_id TEXT NOT NULL REFERENCES videos(id), "
    "proposal_id TEXT REFERENCES proposals(id), item TEXT, source TEXT NOT NULL, verdict TEXT NOT NULL, "
    "comment TEXT, video_t REAL, status TEXT, at TEXT, updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS outcomes (id TEXT PRIMARY KEY, video_id TEXT NOT NULL REFERENCES videos(id), "
    "proposal_id TEXT, decision_id TEXT REFERENCES decisions(id), result TEXT, at TEXT, updated_at TEXT)",
    "CREATE INDEX IF NOT EXISTS proposals_video ON proposals(video_id)",
    "CREATE INDEX IF NOT EXISTS decisions_proposal ON decisions(proposal_id)",
    "CREATE INDEX IF NOT EXISTS outcomes_decision ON outcomes(decision_id)",
]


# ----------------------------------------------------------------------------- settings


def db_name() -> str | None:
    if "PYTEST_CURRENT_TEST" in os.environ and not os.environ.get("STUDIO_CONFIG"):
        return None  # a test never reaches the owner's own database, whatever it undid
    name = config.user_settings_quiet().taste_db
    return name if name and DB_NAME.match(name) else None


def wrangler() -> str | None:
    s = config.user_settings_quiet().taste_wrangler
    if s:
        p = Path(s).expanduser()
        return str(p) if p.exists() else None
    return shutil.which("wrangler")


@contextlib.contextmanager
def _wrangler_env():
    """wrangler's environment: never its own log files (they'd keep the owner's words for 30
    days), and the owner's account when they have more than one. Older wrangler ignores
    WRANGLER_WRITE_LOGS, so its logs go to a folder of this call's own, removed afterwards."""
    logs = tempfile.mkdtemp(prefix="wrangler-logs-", dir=home())
    env = {
        **os.environ,
        "WRANGLER_WRITE_LOGS": "false",
        "WRANGLER_SEND_METRICS": "false",
        "WRANGLER_LOG_PATH": logs,
    }
    account = config.user_settings_quiet().taste_account
    if account:
        env["CLOUDFLARE_ACCOUNT_ID"] = account
    try:
        yield env
    finally:
        shutil.rmtree(logs, ignore_errors=True)


def _error_line(text: str) -> str:
    """wrangler's error, never SQL or the owner's words: only its own ✘ [ERROR] line."""
    for ln in text.splitlines():
        if "[ERROR]" in ln:
            msg = ln.split("[ERROR]", 1)[1].strip()
            # D1 can quote part of the statement it refused: anything quoted is masked.
            return re.sub(r"'[^']*'?|\"[^\"]*\"?|`[^`]*`?", "'…'", msg)[:200]
    return "failed"


def home() -> Path:
    """<studio root>/_taste: the queue and sync state, owner-only, outside every repository."""
    d = config.studio_root() / "_taste"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


@contextlib.contextmanager
def _locked():
    fd = os.open(home() / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_private(p: Path, text: str) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, p)


# ----------------------------------------------------------------------------- rows


def _id(*parts: object) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:20]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _window(lines: list[dict], t0: float | None, t1: float | None, pad: float = 2.0, cap: int = 1500) -> str:
    """The transcript around a moment: whole phrases, already redacted of private terms."""
    if t0 is None:
        return ""
    t1 = t0 if t1 is None else t1
    text = " ".join(ln["text"] for ln in lines if ln["t1"] >= t0 - pad and ln["t0"] <= t1 + pad)
    return text[:cap]


def _phrases(w: Work) -> list[dict]:
    """The transcript as phrases, private terms redacted (as in the plan request)."""
    from . import planning
    from .privacy_rules import Rules
    from .steps.look import redact
    from .timeline import words_from_whisper

    p = w / "transcript" / "words.json"
    if not p.exists():
        return []
    lines = planning.lines(words_from_whisper(read_json(p)))
    rules = Rules.load(config.private_terms_file())
    return [
        {**ln, "text": t} for ln, t in zip(lines, redact([ln["text"] for ln in lines], rules), strict=True)
    ]


def scrubber():
    """A function that masks private spans in any text (or any strings inside lists and dicts):
    a term from the owner's private list becomes "[private term N]", and secrets, emails and ids
    become their kind. Only the span goes, so a comment around it keeps its meaning."""
    from .privacy_rules import EMAIL, LONG_HEX, TOKEN_PATTERNS, UUID, Rules

    rules = Rules.load(config.private_terms_file())
    pats = [(rx, f"[private term {n}]") for rx, _sev, n in rules.private_terms if not rx.match("")]
    pats += [(rx, "[secret]") for _name, rx in TOKEN_PATTERNS]
    pats += [(EMAIL, "[email]"), (UUID, "[id]"), (LONG_HEX, "[id]")]

    def scrub(v):
        if isinstance(v, str):
            # Every match is found in the original text, and overlapping ones are joined into one
            # span (labelled by the longest), so a shorter term can't break a longer one apart.
            spans = sorted(
                (m.start(), m.end(), label)
                for rx, label in pats
                for m in rx.finditer(v)
                if m.end() > m.start()
            )
            joined: list[list] = []
            for a, b, label in spans:
                if joined and a < joined[-1][1]:
                    last = joined[-1]
                    if b - a > last[3]:
                        last[2], last[3] = label, b - a
                    last[1] = max(last[1], b)
                else:
                    joined.append([a, b, label, b - a])
            out, pos = [], 0
            for a, b, label, _n in joined:
                out += [v[pos:a], label]
                pos = b
            return "".join(out) + v[pos:]
        if isinstance(v, list):
            return [scrub(x) for x in v]
        if isinstance(v, dict):
            return {k: scrub(x) for k, x in v.items()}
        return v

    return scrub


TEXT_COLUMNS = ("item", "transcript", "reason", "comment", "name", "by")
JSON_COLUMNS = ("proposal", "result")


def _scrubbed(tables: dict[str, list[dict]]) -> dict[str, list[dict]]:
    scrub = scrubber()
    for rs in tables.values():
        for r in rs:
            for c in TEXT_COLUMNS:
                if isinstance(r.get(c), str):
                    r[c] = scrub(r[c])
            for c in JSON_COLUMNS:
                if isinstance(r.get(c), str):
                    r[c] = json.dumps(scrub(json.loads(r[c])), ensure_ascii=False, sort_keys=True)
    return tables


def video_id(w: Work) -> str:
    """The video's id in the dataset: a hash of its folder's name. Never the name itself (a folder
    is named after the recording, which can hold a private term), and never the masked name either,
    which would change whenever the private list does. The masked name is in `videos.name`."""
    return "v" + _id(w.path.name)


def _num(x: object) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def rows(w: Work) -> dict[str, list[dict]]:
    """The work folder as rows: what the agent proposed, what the owner did, what came of it.
    Every text in them has its private spans masked (see scrubber)."""
    from . import decisions as decisions_mod
    from . import owner_requests, privacy_groups
    from . import review_page as rp
    from .steps import state
    from .steps.render import _settings as render_settings

    vid = video_id(w)
    words = _phrases(w)
    m = rp.build(w, with_states=False)
    plan = w.plan
    now = _now()
    props: dict[str, dict] = {}

    def prop(item: str, kind: str, t0=None, t1=None, proposal=None, reason="", by="agent", pad=2.0) -> None:
        props[item] = {
            "id": _id(vid, item),
            "video_id": vid,
            "kind": kind,
            "item": item,
            "t0": _num(t0),
            "t1": _num(t1),
            "transcript": _window(words, _num(t0), _num(t1), pad),
            "proposal": json.dumps(proposal or {}, ensure_ascii=False, sort_keys=True),
            "reason": reason or "",
            "by": by,
            "updated_at": now,
        }

    for c in m.get("cuts") or []:
        prop(
            f"cut:{c['n']}", "cut", c["source_in"], c["source_out"], {"kind": c.get("kind")}, c.get("why", "")
        )
    src_clips = {c.get("name"): c for c in plan.get("clips") or []}
    for c in m.get("clips") or []:
        s = src_clips.get(c["name"], {})
        prop(
            f"clip:{c['name']}",
            "clip",
            s.get("source_in"),
            s.get("source_out"),
            {"hook": c.get("hook"), "post": c.get("post"), "seconds": c.get("seconds")},
            c.get("why", ""),
            pad=0.5,
        )
    for i, c in enumerate(plan.get("chapters") or []):
        prop(f"chapter:{i}", "chapter", c.get("source_time"), None, {"title": c.get("title")}, pad=8.0)
    kit = m.get("kit") or {}
    for i, t in enumerate(kit.get("titles") or []):
        prop(f"title:{i}", "title", proposal={"title": t})
    if kit.get("description"):
        prop("description", "description", proposal={"description": kit["description"]})
    if kit.get("tags"):
        prop("tags", "tags", proposal={"tags": kit["tags"]})
    for i, p in enumerate(kit.get("posts") or []):
        prop(f"post:{i}", "post", proposal={"post": p})
    for t in m.get("thumbnails") or []:
        prop(f"thumb:{t['file']}", "thumbnail", proposal={"text": t.get("text")}, reason=t.get("why", ""))
    for c in m.get("checks") or []:
        prop(
            f"check:{c['id']}",
            "check",
            c.get("source_in"),
            c.get("source_out"),
            {"kind": c.get("kind"), "note": c.get("note")},
            by=c.get("by") or "agent",
        )
    # Privacy groups as the scanner and agents named them: private terms by number, never the term.
    for g in privacy_groups.groups(w):
        seen = [s for s in g.get("sightings") or [] if _num(s.get("t0")) is not None]
        t0 = min((s["t0"] for s in seen), default=None)
        t1 = max((s["t1"] for s in seen), default=None)
        prop(
            f"flag:{g['id']}",
            "flag",
            t0,
            t1,
            # "what" is the scanner's mask (the value's first letters and its length): left out.
            {"kind": g.get("kind"), "title": g.get("title"), "risk": g.get("risk"),
             "sightings": g.get("count"), "seconds_in_cut": g.get("seconds")},
            g.get("why", ""),
            by=g.get("source", "scan"),
            pad=4.0,
        )  # fmt: skip

    dec = decisions_mod.load(w)
    stamp = dec.get("updated_at") or now
    decs: list[dict] = []
    outs: list[dict] = []
    # An outcome "in the render" only for decisions the current render has seen.
    out_file = w / "out" / render_settings(w)["file"]
    dec_file = w / "review" / "decisions.json"
    rendered = (
        state(w, "render")[0] == "done"
        and out_file.exists()
        and (not dec_file.exists() or dec_file.stat().st_mtime <= out_file.stat().st_mtime)
    )

    def decision(item: str, verdict: str, comment: str = "", source: str = "review") -> dict:
        p = props.get(item)
        d = {
            "id": _id(vid, item, "decision"),
            "video_id": vid,
            "proposal_id": p["id"] if p else None,
            "item": item,
            "source": source,
            "verdict": verdict,
            "comment": comment,
            "video_t": None,
            "status": None,
            "at": stamp,
            "updated_at": now,
        }
        decs.append(d)
        if rendered:
            outs.append(
                {
                    "id": _id(vid, item, "outcome"),
                    "video_id": vid,
                    "proposal_id": d["proposal_id"],
                    "decision_id": d["id"],
                    "result": json.dumps({"in_render": True, "verdict": verdict}),
                    "at": stamp,
                    "updated_at": now,
                }
            )
        return d

    for gid, v in (dec.get("flags") or {}).items():
        decision(f"flag:{gid}", v)
    notes = dec.get("notes") or {}
    for cid, v in (dec.get("checks") or {}).items():
        decision(f"check:{cid}", v, notes.get(cid, ""))
    for cid, note in notes.items():
        if cid not in (dec.get("checks") or {}):
            decision(f"check:{cid}", "note", note)
    for name, v in (dec.get("clips") or {}).items():
        decision(f"clip:{name}", v)
    if isinstance(dec.get("thumbnail"), dict) and dec["thumbnail"].get("file"):
        decision(f"thumb:{dec['thumbnail']['file']}", "picked", dec["thumbnail"].get("text") or "")

    for r in owner_requests.load(w):
        item = r.get("item") or "video"
        p = props.get(item)
        verdict = (
            "bring_back"
            if item.startswith("cut:") and r["text"].startswith("Bring this cut back")
            else "comment"
        )
        d = {
            "id": _id(vid, "comment", r["id"]),
            "video_id": vid,
            "proposal_id": p["id"] if p else None,
            "item": item,
            "source": "comment",
            "verdict": verdict,
            "comment": r["text"],
            "video_t": _num(r.get("video_t")),
            "status": r["status"],
            "at": r.get("at") or now,
            "updated_at": now,
        }
        decs.append(d)
        if r["status"] == "done":
            outs.append(
                {
                    "id": _id(vid, "comment", r["id"], "outcome"),
                    "video_id": vid,
                    "proposal_id": d["proposal_id"],
                    "decision_id": d["id"],
                    "result": json.dumps({"reply": r.get("reply") or ""}, ensure_ascii=False),
                    "at": r.get("done_at") or now,
                    "updated_at": now,
                }
            )

    tl = read_json(w / "cut" / "timeline.json") if (w / "cut" / "timeline.json").exists() else {}
    video = {
        "id": vid,
        "name": m.get("title") or w.path.name,  # masked with the rest below
        "duration": _num(m.get("duration")),
        "cut_seconds": _num(tl.get("duration")),
        "updated_at": now,
    }
    return _scrubbed(
        {"videos": [video], "proposals": list(props.values()), "decisions": decs, "outcomes": outs}
    )


def _digest(row: dict) -> str:
    return hashlib.sha1(
        json.dumps({k: v for k, v in row.items() if k not in ("updated_at", "at")}, sort_keys=True).encode()
    ).hexdigest()


# ----------------------------------------------------------------------------- SQL


def literal(v: object) -> str:
    """A SQLite literal for a value we wrote ourselves (text, numbers, None)."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v) if v == v and v not in (float("inf"), float("-inf")) else "NULL"
    s = str(v).replace("\x00", "")
    return "'" + s.replace("'", "''") + "'"


def statement(op: dict) -> str:
    table = op["table"]
    cols = TABLES[table]  # KeyError for anything we didn't define
    if op["op"] == "delete":
        return f"DELETE FROM {table} WHERE id = {literal(op['id'])};"
    row = op["row"]
    names = ", ".join(cols)
    values = ", ".join(literal(row.get(c)) for c in cols)
    update = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
    return f"INSERT INTO {table} ({names}) VALUES ({values}) ON CONFLICT(id) DO UPDATE SET {update};"


def schema_sql() -> str:
    return "\n".join(
        [
            DEFER_FK,
            *(s + ";" for s in SCHEMA),
            f"INSERT OR REPLACE INTO meta VALUES ('schema_version', '{SCHEMA_VERSION}');",
        ]
    )


# ----------------------------------------------------------------------------- queue and flush

ORDER = {"videos": 0, "proposals": 1, "decisions": 2, "outcomes": 3}


def sync(w: Work, full: bool = False, flush_now: bool = True, patient: bool = False) -> dict:
    """Queue the rows that changed since the last sync (all of them with full), then flush."""
    if not db_name():
        return {"queued": 0, "sent": 0, "error": "taste_db isn't set"}
    vid = video_id(w)
    with _locked():
        state_file = home() / "state" / f"{_id(w.path.name)}.json"  # local, and still never the name
        state_file.parent.mkdir(exist_ok=True, mode=0o700)
        legacy = home() / "state" / f"{w.path.name}.json"  # before the name was hashed
        if legacy.exists() and not state_file.exists():
            legacy.rename(state_file)
        old = read_json(state_file, {}) if state_file.exists() else {}
        q = home() / "queue.jsonl"
        current = rows(w)
        outcome_of = {
            **(old.get("_outcome_of") or {}),
            **{o["id"]: o["decision_id"] for o in current["outcomes"]},
        }
        # Older versions used the folder's name as the video's id: everything under it moves.
        moved = bool(old) and old.get("_video_id", w.path.name) != vid
        kept_done = set() if moved else set(old.get("_done") or [])
        new: dict = {}
        ops: list[dict] = []
        for table, rs in sorted(current.items(), key=lambda kv: ORDER[kv[0]]):
            new[table] = {}
            for r in rs:
                h = _digest(r)
                new[table][r["id"]] = h
                if full or (old.get(table) or {}).get(r["id"]) != h:
                    ops.append({"op": "upsert", "table": table, "row": r, "video": vid})
                if table == "decisions" and r["source"] == "comment" and r["status"] == "done":
                    kept_done.add(r["id"])
        # A comment taken back, or a decision undone, leaves the dataset too (outcomes first). A
        # finished comment that requests.json pruned to keep its size is history: it stays.
        from . import owner_requests

        kept_done -= {_id(vid, "comment", rid) for rid in owner_requests.removed(w)}  # removed on purpose
        for table in ("outcomes", "decisions"):
            for rid in sorted(set(old.get(table) or {}) - set(new[table])):
                if (rid if table == "decisions" else outcome_of.get(rid)) in kept_done:
                    new[table][rid] = old[table][rid]
                    continue
                ops.append({"op": "delete", "table": table, "id": rid, "video": vid})
        if moved:
            # Its rows under the old ids leave the database, children first; they're all being
            # sent under the new ones.
            for table in ("outcomes", "decisions", "proposals", "videos"):
                for rid in sorted(set(old.get(table) or {}) - set(new[table])):
                    if not any(o.get("op") == "delete" and o.get("id") == rid for o in ops):
                        ops.append({"op": "delete", "table": table, "id": rid, "video": vid})
        new["_video_id"] = vid
        new["_done"] = sorted(kept_done & set(new["decisions"]))
        new["_outcome_of"] = {k: v for k, v in outcome_of.items() if k in new["outcomes"]}
        if full:
            # This video again from scratch: its queued upserts are replaced (so one the database
            # refused, a new or restored database missing rows, can't keep blocking the queue).
            # Other videos' rows and every queued delete stay. One write, after everything above.
            lines = q.read_text().splitlines() if q.exists() else []
            kept = [ln for ln in lines if not _upsert_of(ln, vid)]
            _write_private(
                q,
                "".join(ln + "\n" for ln in kept)
                + "".join(json.dumps(op, ensure_ascii=False) + "\n" for op in ops),
            )
        elif ops:
            fd = os.open(q, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a+") as fh:
                end = fh.seek(0, os.SEEK_END)
                if end:  # a line cut short (a crash, a full disk) must not swallow the next one
                    fh.seek(end - 1)
                    last = fh.read(1)
                    fh.seek(0, os.SEEK_END)
                    if last != "\n":
                        fh.write("\n")
                for op in ops:
                    fh.write(json.dumps(op, ensure_ascii=False) + "\n")
        _write_private(state_file, json.dumps(new))
    out = {"queued": len(ops), "sent": 0, "error": None}
    if flush_now:
        out.update(flush(patient=patient))
    return out


def _upsert_of(line: str, vid: str) -> bool:
    """Whether a queued line is an upsert of this video's rows."""
    try:
        op = json.loads(line)
    except ValueError:
        return False
    if not isinstance(op, dict) or op.get("op") != "upsert":
        return False
    row = op.get("row") if isinstance(op.get("row"), dict) else {}
    owner = op.get("video") or row.get("video_id") or (row.get("id") if op.get("table") == "videos" else None)
    return owner == vid


def _execute_file(sql: str) -> tuple[bool, str]:
    bin_ = wrangler()
    name = db_name()
    if not bin_ or not name:
        return False, "wrangler isn't installed" if not bin_ else "taste_db isn't set"
    path = home() / f"flush-{os.getpid()}-{threading.get_ident()}.sql"
    _write_private(path, sql)
    try:
        with _wrangler_env() as env:
            r = subprocess.run(
                [bin_, "d1", "execute", name, "--remote", "--file", str(path), "--yes"],
                cwd=str(home()),
                capture_output=True,
                text=True,
                timeout=WRANGLER_TIMEOUT,
                stdin=subprocess.DEVNULL,
                env=env,
            )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"wrangler didn't finish ({type(e).__name__})"
    finally:
        path.unlink(missing_ok=True)
    if r.returncode != 0:
        return False, f"wrangler exited {r.returncode}: {_error_line((r.stderr or '') + (r.stdout or ''))}"
    return True, ""


BACKOFF = 60  # seconds an automatic flush waits after a failure


def last_error() -> dict | None:
    p = home() / "last-error.json"
    doc = read_json(p, None) if p.exists() else None
    return doc if isinstance(doc, dict) else None


def flush(patient: bool = False) -> dict:
    """Send the queue to the database. On failure (offline, signed out, a statement refused) it
    stays queued and the failure is kept for `studio taste status`; a patient (automatic) flush
    waits a minute after a failure instead of retrying on every save."""
    if not db_name():
        return {"sent": 0, "error": "taste_db isn't set"}
    with _locked():
        failed = last_error()
        if patient and failed and time.time() - float(failed.get("at") or 0) < BACKOFF:
            return {"sent": 0, "error": f"waiting after the last failure: {failed.get('error')}"}
        for stale in home().glob("flush-*.sql"):  # left by a process stopped mid-flush
            stale.unlink(missing_ok=True)
        q = home() / "queue.jsonl"
        lines = q.read_text().splitlines() if q.exists() else []
        if not lines:
            (home() / "last-error.json").unlink(missing_ok=True)  # nothing left that could fail
            return {"sent": 0, "error": None}
        sent = 0
        error = None
        first = True
        while sent < len(lines):
            chunk = lines[sent : sent + BATCH]
            stmts = []
            for ln in chunk:
                try:
                    stmts.append(statement(json.loads(ln)))
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue  # a line cut short or not an op: nothing to send
            sql = "\n".join(([schema_sql()] if first else [DEFER_FK]) + stmts)
            ok, err = _execute_file(sql)
            if not ok:
                error = err
                break
            first = False
            sent += len(chunk)
        _write_private(q, "".join(ln + "\n" for ln in lines[sent:]))
        if error:
            _write_private(home() / "last-error.json", json.dumps({"at": time.time(), "error": error}))
        else:
            (home() / "last-error.json").unlink(missing_ok=True)
    return {"sent": sent, "error": error}


def pending() -> int:
    q = home() / "queue.jsonl"
    return len(q.read_text().splitlines()) if q.exists() else 0


class Syncer:
    """The review server's writer: a burst of saves becomes one sync a few seconds later."""

    def __init__(self, w: Work, delay: float = 5.0):
        self.w, self.delay = w, delay
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def poke(self) -> None:
        if not db_name():
            return
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self.delay, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        with contextlib.suppress(Exception):  # the dataset never breaks the review page
            sync(self.w, patient=True)

    def cancel(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()


def sync_detached(w: Work) -> None:
    """From a CLI command that exits right away: sync in a process of its own."""
    if not db_name():
        return
    with contextlib.suppress(OSError):
        subprocess.Popen(
            [sys.executable, "-m", "studio", "taste", "sync", str(w.path), "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )


# ----------------------------------------------------------------------------- export

EXPORT_SQL = (
    "SELECT d.id AS decision_id, d.item, d.source, d.verdict, d.comment, d.video_t, d.status, "
    "p.kind, p.t0, p.t1, p.transcript, p.proposal, p.reason, p.by, v.name AS video, o.result "
    "FROM decisions d JOIN videos v ON v.id = d.video_id "
    "LEFT JOIN proposals p ON p.id = d.proposal_id "
    "LEFT JOIN outcomes o ON o.decision_id = d.id "
    "ORDER BY v.id, d.at, d.id"
)

SYSTEM = (
    "You edit screen-recorded videos for their owner. Given something you proposed for a video (a cut, a "
    "privacy flag, a clip, a chapter, a title, a thumbnail...), with the transcript around it and your reason, "
    "say what the owner does with it and why, in their terms."
)


def _clock(t: object) -> str:
    t = _num(t)
    return "" if t is None else f"{int(t // 60)}:{int(t % 60):02d}"


def chat_record(r: dict) -> dict:
    """One decision as a chat fine-tuning example."""
    try:
        prop = json.loads(r.get("proposal") or "{}")
    except ValueError:
        prop = {}
    when = _clock(r.get("t0"))
    if r.get("t1") is not None and r.get("t1") != r.get("t0"):
        when += f"–{_clock(r['t1'])}"
    user = [f"Video: {r.get('video')}", f"Proposal: {r.get('kind') or r.get('item') or 'the whole video'}"]
    if when:
        user.append(f"At: {when} (source)")
    if prop:
        user.append("What I proposed: " + json.dumps(prop, ensure_ascii=False, sort_keys=True))
    if r.get("reason"):
        user.append(f"Why: {r['reason']}")
    if r.get("transcript"):
        user.append(f"Said around it: {r['transcript']}")
    if r.get("source") == "comment" and r.get("video_t") is not None:
        user.append(f"The owner was at {_clock(r['video_t'])} in the cut")
    answer = [f"Verdict: {r.get('verdict')}"]
    if r.get("comment"):
        answer.append(f"Comment: {r['comment']}")
    try:
        result = json.loads(r.get("result") or "null")
    except ValueError:
        result = None
    if isinstance(result, dict) and result.get("reply"):
        answer.append(f"What changed: {result['reply']}")
    return {
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "\n".join(user)},
            {"role": "assistant", "content": "\n".join(answer)},
        ]
    }


def query(sql: str) -> list[dict]:
    bin_, name = wrangler(), db_name()
    if not bin_ or not name:
        raise SystemExit("taste: set taste_db (and taste_wrangler if wrangler isn't on PATH) in "
                         f"{config.user_config_file()}")  # fmt: skip
    try:
        with _wrangler_env() as env:
            r = subprocess.run(
                [bin_, "d1", "execute", name, "--remote", "--json", "--yes", "--command", sql],
                cwd=str(home()),
                capture_output=True,
                text=True,
                timeout=WRANGLER_TIMEOUT,
                stdin=subprocess.DEVNULL,
                env=env,
            )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SystemExit(f"taste: wrangler didn't finish ({type(e).__name__})") from None
    if r.returncode != 0:
        raise SystemExit(f"taste: wrangler exited {r.returncode}: {_error_line(r.stderr + r.stdout)}")
    try:
        doc = json.loads(r.stdout)
        return [row for part in doc for row in part.get("results") or []]
    except (ValueError, TypeError, AttributeError):
        raise SystemExit("taste: wrangler's answer wasn't the JSON expected") from None


def export(out: Path | None = None) -> tuple[Path, int]:
    """Query the database and write chat fine-tuning JSONL (owner-only)."""
    recs = [chat_record(r) for r in query(EXPORT_SQL)]
    out = out or home() / "exports" / f"taste-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_private(out, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
    return out, len(recs)
