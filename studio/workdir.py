"""One folder per recording, and the bookkeeping that makes every step resumable.

Layout of a work folder (all paths relative to it):

  source.json              what the recording is made of (studio init)
  plan/edit.json           the editorial plan (written by a person or an agent)
  plan/<name>.json         other candidate plans (e.g. plan/auto.json); the review page picks one
  review/decisions.json    the owner's choices on the review page (edit, clips, thumbnail, checks,
                           privacy); see studio/decisions.py
  review/notes.json        moments a planner or agent wants the owner to look at
  privacy/decisions.json   the privacy choices the render reads (kept in step with the above)
  .studio/done/<step>.json fingerprint of what each finished step was built from

A step is skipped when its done-file matches the current fingerprint of its inputs and
parameters and all its outputs exist. Change an input (a new plan, a privacy decision) and only
the steps downstream of it run again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

QUICK_HASH_LIMIT = 8 * 2**20  # files larger than this are hashed by size + head + tail

# A candidate plan's name: plan/<name>.json. draft.json (not checked yet) and *.prev.json
# (backups) are never candidates.
PLAN_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,40}")
NOT_PLANS = ("draft",)

# Settings the owner (or studio) set that are not editorial: they carry over from plan/edit.json
# into a draft being checked, or into another candidate plan picked on the review page, unless
# that plan sets them itself, so manual blurs or an output name are never dropped.
OWNER_KEYS = ("privacy", "output", "captions", "transcribe", "look", "camera", "tighten")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def write_json(path: Path, data: Any) -> None:
    """Write atomically, so a crash never leaves half a file that looks finished."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def file_fingerprint(path: Path) -> str:
    path = Path(path)
    if not path.exists():
        return "missing"
    if path.is_dir():
        h = hashlib.sha256()
        for p in sorted(path.rglob("*")):
            if p.is_file():
                h.update(str(p.relative_to(path)).encode())
                h.update(file_fingerprint(p).encode())
        return h.hexdigest()[:16]
    size = path.stat().st_size
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as fh:
        if size <= QUICK_HASH_LIMIT:
            h.update(fh.read())
        else:
            h.update(fh.read(2**20))
            fh.seek(size - 2**20)
            h.update(fh.read(2**20))
    return h.hexdigest()[:16]


def fingerprint(inputs: list[Path], params: Any) -> str:
    h = hashlib.sha256()
    for p in inputs:
        h.update(str(p).encode())
        h.update(file_fingerprint(p).encode())
    h.update(json.dumps(params, sort_keys=True, default=str).encode())
    return h.hexdigest()[:20]


def is_plan_name(name: object) -> bool:
    return isinstance(name, str) and bool(PLAN_NAME.fullmatch(name)) and name not in NOT_PLANS


def merge_owner_settings(plan: dict, current: dict, notes: list[str] | None = None) -> dict:
    """`plan` with the owner's settings from `current` (plan/edit.json) where it has none.

    Manual privacy blurs are always the union of both: picking another edit must never unblur
    something the owner blurred by hand.
    """
    out = dict(plan)
    say = notes.append if notes is not None else (lambda _m: None)
    for key in OWNER_KEYS:
        missing = key not in plan or (key == "privacy" and not isinstance(plan.get(key), dict))
        if key in current and missing:
            out[key] = current[key]
            say(f"kept {key} from the current plan")
    cur_manual = list((current.get("privacy") or {}).get("manual") or [])
    if cur_manual and isinstance(out.get("privacy"), dict):
        mine = list(out["privacy"].get("manual") or [])
        extra = [m for m in cur_manual if m not in mine]
        if extra:
            out["privacy"] = {**out["privacy"], "manual": mine + extra}
            say(f"kept {len(extra)} manual blur(s) from the current plan")
    cm, pm = current.get("mascot"), plan.get("mascot")
    if pm is None and cm is not None:
        out["mascot"] = cm
        say("kept mascot from the current plan")
    elif isinstance(pm, dict) and isinstance(cm, dict):
        extra = {k: v for k, v in cm.items() if k not in pm and k not in ("name", "parts", "why")}
        if extra:
            out["mascot"] = {**pm, **extra}
            say(f"kept mascot settings {', '.join(sorted(extra))} from the current plan")
    return out


def safest_privacy(privacies: list[object]) -> dict:
    """One privacy setting from several plans' (the first is the base): every manual blur any of
    them has, and unreviewed flags blurred unless every plan leaves them visible."""
    dicts = [p for p in privacies if isinstance(p, dict)]
    out = dict(dicts[0]) if dicts and dicts[0] is privacies[0] else {}
    manual: list = []
    for d in dicts:
        for m in d.get("manual") or [] if isinstance(d.get("manual"), list) else []:
            if _is_blur(m) and m not in manual:
                manual.append(m)
    if manual:
        out["manual"] = manual
    every_keep = (
        bool(dicts) and len(dicts) == len(privacies) and all(d.get("pending") == "keep" for d in dicts)
    )
    if not every_keep and out.get("pending") == "keep":
        out["pending"] = "blur"
    return out


def _read_dict(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class Work:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser().resolve()

    def __truediv__(self, rel: str) -> Path:
        return self.path / rel

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def source(self) -> dict:
        return read_json(self / "source.json")

    @property
    def review(self) -> dict:
        """review/decisions.json as written (studio.decisions reads it with validation)."""
        return _read_dict(self / "review" / "decisions.json")

    @property
    def plan_name(self) -> str:
        """The plan studio renders: the one picked on the review page, else edit."""
        chosen = self.review.get("edit")
        if is_plan_name(chosen) and (self / "plan" / f"{chosen}.json").is_file():
            return chosen
        return "edit"

    @property
    def plan_path(self) -> Path:
        return self / "plan" / f"{self.plan_name}.json"

    @property
    def plan(self) -> dict:
        """The plan every step reads: the chosen candidate (with the owner's settings from
        plan/edit.json), plus any blur boxes drawn on the review page.

        Once an edit has been picked on the review page, privacy is the safest of every candidate
        plan's (all their manual blurs; pending flags blurred unless every plan says keep), so
        switching between edits never unblurs anything. Without a pick, plan/edit.json is used
        exactly as written, as before the review page existed. The owner's default presenter
        (studio.presenter) fills in a plan that names none.
        """
        edit = self / "plan" / "edit.json"
        base = read_json(edit) if edit.exists() else {}
        name = self.plan_name
        plan = base if name == "edit" else merge_owner_settings(read_json(self.plan_path), base)
        # Any pick, even of a plan since removed (which renders edit.json): once the owner has
        # picked, privacy stays the safest of every candidate, so nothing that was blurred while
        # the pick existed comes back unblurred. Deliberate: erring towards blur.
        if is_plan_name(self.review.get("edit")):
            others = [p for p in sorted((self / "plan").glob("*.json")) if is_plan_name(p.stem)]
            # A plan without privacy settings of its own renders with edit.json's.
            privs = [plan.get("privacy")] + [
                d.get("privacy") if isinstance(d.get("privacy"), dict) else base.get("privacy")
                for d in map(_read_dict, others)
            ]
            safe = safest_privacy(privs)
            if safe or "privacy" in plan:
                plan = {**plan, "privacy": safe}
        blurs = [b for b in self.review.get("blurs") or [] if _is_blur(b)]
        if blurs:
            priv = dict(plan.get("privacy") or {})
            mine = list(priv.get("manual") or [])
            add = [{k: b[k] for k in ("t0", "t1", "x", "y", "w", "h")} for b in blurs]
            priv["manual"] = mine + [m for m in add if m not in mine]
            plan = {**plan, "privacy": priv}
        if not plan or os.environ.get("STUDIO_MASCOT"):  # a mascot asked for in the environment wins
            return plan
        # The owner's default presenter wherever the plan names none: applied here, as the plan is
        # read, and never written into a file, so a later change to the owner's config (or a flag)
        # takes effect and a default is never mistaken for a choice.
        from .config import user_settings
        from .presenter import apply_default

        return apply_default(plan, user_settings())[0]

    def done_file(self, step: str) -> Path:
        return self / ".studio" / "done" / f"{step}.json"

    def is_done(self, step: str, fp: str, outputs: list[Path]) -> bool:
        d = self.done_file(step)
        if not d.exists():
            return False
        rec = read_json(d)
        return rec.get("fingerprint") == fp and all(Path(o).exists() for o in outputs)

    def mark_done(self, step: str, fp: str, outputs: list[Path], metrics: dict) -> None:
        write_json(
            self.done_file(step),
            {
                "step": step,
                "fingerprint": fp,
                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "outputs": [str(Path(o).relative_to(self.path)) for o in outputs],
                "metrics": metrics,
            },
        )

    def log(self, step: str) -> Path:
        p = self / "logs" / f"{step}.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p


def _is_blur(b: object) -> bool:
    return isinstance(b, dict) and all(
        isinstance(b.get(k), (int, float)) and not isinstance(b.get(k), bool)
        for k in ("t0", "t1", "x", "y", "w", "h")
    )
