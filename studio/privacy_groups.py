"""Privacy flags as decisions: one decision per thing on screen, not one per sighting.

The privacy scan finds the same thing many times (a URL in an address bar is a new flag every
time the page scrolls). Here those sightings are grouped into decisions the owner makes once:

- **scan groups**: every flag with the same kind, label and masked preview (the same email, the
  same URL, the same private term) is one group;
- **agent flags**: things an agent saw that the scan can't name (a chat sidebar, a memory answer),
  written to review/notes.json under "flags" with a title, what it shows, why it's flagged, a risk
  and the regions on screen. An agent flag can `join` scan groups, so a URL the scan found in some
  frames and an agent boxed in others is still one decision. A `"tracked": true` agent flag's
  regions follow the thing frame by frame (an agent tracked it through scrolls), so once blurred
  they replace the scan's coarse box for each joined sighting they reach in time and on screen;
  a sighting they don't reach keeps its own box and decision;
- in flag mode, blur boxes a plan asked for (`privacy.manual`) that no agent flag explains become
  flags too, grouped by where they sit on screen.

The owner decides each group "blur" or "keep" (review/decisions.json, "flags"). What gets blurred:

- flag mode (`privacy_mode = "flag"` in the owner's config, or `"mode": "flag"` in a plan's
  privacy): only what the owner marked "blur", plus boxes they drew themselves;
- blur mode (the default, as before): red flags and agent flags are blurred and amber ones follow
  the plan's `pending`, until the owner decides otherwise.

Either way an export for upload refuses while any group in the cut is undecided.

    review/notes.json
    {"flags": [{"id": "signin-email", "title": "Sign-in email in the terminal",
                "what": "The account email setup prints", "why": "It's a personal address",
                "risk": "high", "joins": ["email|email address|jo•••"],
                "regions": [{"t0": 1591, "t1": 1609, "x": 30, "y": 478, "w": 440, "h": 34}]}]}
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import config, decisions
from .privacy_rules import AUTO
from .workdir import Work, read_json

MODES = config.PRIVACY_MODES
RISKS = ("high", "medium", "low")
# How a blurred region looks: plain (delogo) by default, or "red", a solid red fill on top.
STYLES = ("red",)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
MAX_AGENT_FLAGS = 500
MAX_REGIONS = 400

# How risky each kind of finding is, highest first: what the review page shows first.
KIND_RISK = {
    "secret": 100,
    "card": 96,
    "email": 92,
    "phone": 88,
    "address": 80,
    "id": 66,
    "url": 62,
    "private term": 55,
    "sensitive": 25,
    "plan blur": 50,
}
RISK_SCORE = {"high": 94, "medium": 60, "low": 30}  # +5: an agent looked at it

WHY = {
    "secret": "Looks like a key or token: anyone who sees it could use it.",
    "card": "A card number.",
    "email": "An email address: personal, and an account login.",
    "phone": "A phone number.",
    "address": "Looks like a street address.",
    "id": "An account or database id.",
    "url": "A private or preview address (your own servers, a workers.dev or localhost URL).",
    "private term": "A term from your private list.",
    "sensitive": "A word that often sits next to private information. Usually fine on its own.",
    "plan blur": "The plan blurred this region; nothing says why yet.",
}


def level(score: float) -> str:
    return "high" if score >= 80 else "medium" if score >= 50 else "low"


def mode(w: Work) -> str:
    """ "flag" or "blur": the plan's privacy.mode, else the owner's privacy_mode, else "blur"."""
    p = (w.plan.get("privacy") or {}) if isinstance(w.plan.get("privacy"), dict) else {}
    if p.get("mode") in MODES:
        return p["mode"]
    return config.user_settings_quiet().privacy_mode or "blur"


def scan_key(f: dict) -> str:
    return f"{f.get('kind', '')}|{f.get('label', '')}|{f.get('masked', '')}"


def gid(key: str) -> str:
    return "g" + hashlib.sha1(key.encode()).hexdigest()[:10]


def _num(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e7


def _region(r: object) -> dict | None:
    if not isinstance(r, dict) or not all(_num(r.get(k)) for k in ("t0", "t1", "x", "y", "w", "h")):
        return None
    if round(float(r["t1"]), 2) <= round(float(r["t0"]), 2) or r["w"] < 4 or r["h"] < 4 or r["t0"] < 0:
        return None  # rounded first: a region that rounds to nothing would blur nothing
    return {"t0": round(float(r["t0"]), 2), "t1": round(float(r["t1"]), 2)} | {
        k: int(round(r[k])) for k in ("x", "y", "w", "h")
    }


def normalize_agent_flag(f: object) -> dict | None:
    if not isinstance(f, dict) or not isinstance(f.get("title"), str) or not f["title"].strip():
        return None
    regions = [
        r for r in map(_region, f.get("regions") or [] if isinstance(f.get("regions"), list) else []) if r
    ]
    joins = (
        [str(j)[:300] for j in f.get("joins") or [] if isinstance(j, str)]
        if isinstance(f.get("joins"), list)
        else []
    )
    if not regions and not joins:
        return None
    fid = f["id"] if isinstance(f.get("id"), str) and NAME.fullmatch(f["id"]) else None
    out = {
        "id": fid
        or "a" + hashlib.sha1(json.dumps([f["title"], regions], sort_keys=True).encode()).hexdigest()[:10],
        "title": f["title"].strip()[:200],
        "what": str(f.get("what") or "").strip()[:600],
        "why": str(f.get("why") or "").strip()[:600],
        "risk": f.get("risk") if f.get("risk") in RISKS else "medium",
        "regions": regions[:MAX_REGIONS],
        "joins": joins[:100],
    }
    if isinstance(f.get("by"), str) and f["by"].strip():
        out["by"] = f["by"].strip()[:40]
    if f.get("style") in STYLES:
        out["style"] = f["style"]
    # A track with holes (regions past the cap, or ones the cleaner rejected) isn't whole, so it
    # adds to the scan's boxes instead of replacing them.
    raw = f.get("regions") if isinstance(f.get("regions"), list) else []
    if f.get("tracked") is True and regions and len(regions) == len(raw) <= MAX_REGIONS:
        out["tracked"] = True
    return out


def agent_flags(w: Work) -> list[dict]:
    """The agent flags in review/notes.json, cleaned (anything malformed is dropped)."""
    try:
        doc = json.loads((w / "review" / "notes.json").read_text())
    except (FileNotFoundError, ValueError):
        return []
    raw = doc.get("flags") if isinstance(doc, dict) else None
    out, seen = [], set()
    for f in (raw if isinstance(raw, list) else [])[:MAX_AGENT_FLAGS]:
        n = normalize_agent_flag(f)
        if n and n["id"] not in seen:
            seen.add(n["id"])
            out.append(n)
    return out


def _owner_drawn(w: Work) -> list[dict]:
    """Blur boxes the owner drew on the review page: always blurred, never a flag."""
    return [r for r in map(_region, decisions.load(w).get("blurs") or []) if r]


def _plan_blurs(w: Work, agents: list[dict]) -> list[dict]:
    """The plan's manual blurs that are neither the owner's own boxes nor an agent flag's region."""
    priv = w.plan.get("privacy") if isinstance(w.plan.get("privacy"), dict) else {}
    drawn = _owner_drawn(w)
    known = [r for a in agents for r in a["regions"]] + drawn
    out = []
    for m in priv.get("manual") or [] if isinstance(priv.get("manual"), list) else []:
        r = _region(m)
        if r and r not in known and r not in out:
            out.append(r)
    return out


def _term_names() -> list[str]:
    from .privacy_rules import term_lines

    return [t for t, _sev in term_lines(config.private_terms_file())]


def _title(kind: str, label: str, terms: list[str]) -> str:
    if kind == "private term":
        m = re.fullmatch(r"private term (\d+)", label)
        if m and 0 < int(m.group(1)) <= len(terms):
            return f"Private term: “{terms[int(m.group(1)) - 1]}”"
        return "A term from your private list"
    if kind == "sensitive":
        return f"The word “{label}”"
    if kind == "email":
        return "An email address"
    if kind == "url":
        return "A private or preview URL"
    if kind == "secret":
        return f"Looks like a secret ({label})"
    return label[:1].upper() + label[1:]


def groups(w: Work, tl: dict | None = None, dec: dict | None = None, with_terms: bool = False) -> list[dict]:
    """Every privacy decision for this work folder, riskiest first.

    Each group: id, source ("scan" or "agent" or "plan"), kind, title, what, why, risk (high,
    medium, low), score, flag ids (scan flags in it), regions (agent or plan boxes), sightings
    ([{t0, t1, box}] in source seconds and screen pixels), and with a timeline: in_cut, spans (in
    the finished video), seconds (on screen in the cut), prog (first moment in the video).
    decision is "blur", "keep" or None. with_terms resolves "private term 3" to the term itself,
    for the owner's own page only.
    """
    from .timeline import map_range

    dec = decisions.load(w) if dec is None else dec
    chosen = dec.get("flags") or {}
    per_flag = dec.get("privacy") or {}
    flags_doc = read_json(w / "privacy" / "flags.json", {}) if (w / "privacy" / "flags.json").exists() else {}
    flags = flags_doc.get("flags") or []
    agents = agent_flags(w)
    terms = _term_names() if with_terms else []
    joined: dict[str, str] = {}
    for a in agents:
        for j in a["joins"]:
            joined[j] = a["id"]

    out: dict[str, dict] = {}
    for a in agents:
        out[a["id"]] = {
            "id": a["id"],
            "source": "agent",
            "kind": "agent",
            "title": a["title"],
            "what": a["what"],
            "why": a["why"],
            "risk": a["risk"],
            "score": RISK_SCORE[a["risk"]] + 5,
            "flags": [],
            "regions": a["regions"],
            "by": a.get("by", ""),
        }
    for f in flags:
        key = scan_key(f)
        g = joined.get(key) or joined.get(gid(key)) or gid(key)
        if g not in out:
            sev_bonus = 4 if f.get("severity") == AUTO else 0
            score = KIND_RISK.get(f.get("kind", ""), 40) + sev_bonus
            out[g] = {
                "id": g,
                "source": "scan",
                "kind": f.get("kind", ""),
                "label": f.get("label", ""),
                "title": _title(f.get("kind", ""), f.get("label", ""), terms),
                "what": f.get("masked") or "",
                "why": WHY.get(f.get("kind", ""), ""),
                "risk": level(score),
                "score": score,
                "flags": [],
                "regions": [],
                "severity": f.get("severity"),
            }
        grp = out[g]
        grp["flags"].append(f["id"])
        if f.get("severity") == AUTO:
            grp["severity"] = AUTO
    if mode(w) == "flag":
        by_box: dict[tuple, list[dict]] = {}
        for r in _plan_blurs(w, agents):
            by_box.setdefault((r["x"] // 24, r["y"] // 24, r["w"] // 24, r["h"] // 24), []).append(r)
        for rs in by_box.values():
            key = json.dumps(rs[0], sort_keys=True)
            g = "p" + hashlib.sha1(key.encode()).hexdigest()[:10]
            out[g] = {
                "id": g,
                "source": "plan",
                "kind": "plan blur",
                "title": "A region the plan blurred",
                "what": "",
                "why": WHY["plan blur"],
                "risk": "medium",
                "score": KIND_RISK["plan blur"],
                "flags": [],
                "regions": rs,
            }

    by_id = {f["id"]: f for f in flags}
    mode_now = mode(w)
    res = []
    for g in out.values():
        sightings = [
            {"t0": r["t0"], "t1": r["t1"], "box": [r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"]]}
            for r in g["regions"]
        ]
        sightings += [
            {"t0": by_id[i]["t0"], "t1": by_id[i]["t1"], "box": by_id[i]["box"], "flag": i}
            for i in g["flags"]
        ]
        sightings.sort(key=lambda s: s["t0"])
        g["sightings"] = sightings
        g["count"] = len(sightings)
        g["src"] = sightings[0]["t0"] if sightings else None
        g["decision"] = chosen.get(g["id"]) if chosen.get(g["id"]) in ("blur", "keep") else None
        if (
            g["decision"] is None
            and g["flags"]
            and all(per_flag.get(i) in ("blur", "keep") for i in g["flags"])
            and not g["regions"]
        ):
            states = {per_flag[i] for i in g["flags"]}
            g["decision"] = states.pop() if len(states) == 1 else "mixed"
            g["legacy"] = g["decision"]  # decided flag by flag (the old privacy report)
        # Blur mode's defaults count as a decision for what they cover: a red flag is blurred until
        # the owner keeps it, so it doesn't wait on them (flag mode decides nothing by default).
        g["implicit"] = bool(
            g["decision"] is None
            and mode_now == "blur"
            and g["source"] == "scan"
            and all(
                per_flag.get(i) in ("blur", "keep") or by_id[i].get("severity") == AUTO for i in g["flags"]
            )
        )
        if tl is not None:
            spans: list[list[float]] = []
            for s in sightings:
                spans += [[a, b] for a, b in map_range(tl, s["t0"], s["t1"])]
            spans.sort()
            merged: list[list[float]] = []
            for a, b in spans:
                if merged and a <= merged[-1][1] + 0.05:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            g["spans"] = [[round(a, 2), round(b, 2)] for a, b in merged]
            g["in_cut"] = bool(merged)
            g["seconds"] = round(sum(b - a for a, b in merged), 1)
            g["prog"] = g["spans"][0][0] if merged else None
            for s in sightings:  # where each sighting lands in the video, for "show me"
                m = map_range(tl, s["t0"], s["t1"])
                s["prog"] = round(m[0][0], 2) if m else None
        res.append(g)
    res.sort(key=lambda g: (-g["score"], not g.get("in_cut", True), -(g.get("seconds") or 0), g["src"] or 0))
    return res


def undecided(w: Work, tl: dict | None = None) -> list[dict]:
    """Groups in the cut that the owner hasn't decided (what blocks an export)."""
    if tl is None and (w / "cut" / "timeline.json").exists():
        tl = read_json(w / "cut" / "timeline.json")
    return [g for g in groups(w, tl) if g.get("in_cut", True) and g["decision"] is None and not g["implicit"]]


def _tracks(regions: list[dict], f: dict) -> bool:
    """Whether a tracked flag's regions follow a scan sighting: some region overlaps it in time
    and on screen. The scan's box is coarse (every height a scrolling line sat at, the whole line,
    half a second either side), so it can't be checked frame by frame against tight regions;
    `"tracked": true` is the agent's word that its regions are the whole track of the text while
    they overlap it, every copy on screen included (and it checks the render for leaks). Time and
    place are checked apart, as the box is a union over time. A sighting no region reaches keeps its box.
    """
    box = f.get("box")
    if not (isinstance(box, list) and len(box) == 4 and all(_num(v) for v in box)):
        return False
    x0, y0, x1, y1 = box
    return any(
        r["t0"] < f["t1"]
        and r["t1"] > f["t0"]
        and r["x"] < x1
        and r["x"] + r["w"] > x0
        and r["y"] < y1
        and r["y"] + r["h"] > y0
        for r in regions
    )


def blur_targets(w: Work, pending: str = "blur") -> tuple[list[dict], list[dict]]:
    """(scan flags to blur, regions to blur) under the owner's choices and the privacy mode."""
    m = mode(w)
    dec = decisions.load(w)
    chosen = dec.get("flags") or {}
    per_flag = dec.get("privacy") or {}
    flags_doc = read_json(w / "privacy" / "flags.json", {}) if (w / "privacy" / "flags.json").exists() else {}
    flags = flags_doc.get("flags") or []
    agents = agent_flags(w)
    joined = {j: a["id"] for a in agents for j in a["joins"]}
    m_blur = m == "blur"
    # A tracked flag stands in for the scan boxes it joins only when its own regions are blurred;
    # otherwise each sighting falls back to its own decision below, so an explicit blur still holds.
    tracked = {
        a["id"]: a["regions"]
        for a in agents
        if a.get("tracked") and (chosen.get(a["id"]) == "blur" or (chosen.get(a["id"]) is None and m_blur))
    }
    blur_flags = []
    for f in flags:
        key = scan_key(f)
        g = joined.get(key) or joined.get(gid(key)) or gid(key)
        # The agent's blurred, tracked regions replace this sighting's coarse box where they reach
        # it in time and on screen; an explicit blur on this one sighting always keeps its box.
        if g in tracked and per_flag.get(f["id"]) != "blur" and _tracks(tracked[g], f):
            continue
        # An explicit blur, on the group or on this one sighting, always wins: the group's card
        # promises every sighting is covered, and an old per-sighting "keep" must not undo that.
        mine = (chosen.get(g), per_flag.get(f["id"]))
        d = "blur" if "blur" in mine else ("keep" if "keep" in mine else None)
        if d not in ("blur", "keep"):
            d = "keep" if m == "flag" else ("blur" if f.get("severity") == AUTO else pending)
        if d == "blur":
            blur_flags.append(f)
    regions = list(_owner_drawn(w))
    for a in agents:
        d = chosen.get(a["id"])
        if d == "blur" or (d is None and m == "blur"):
            regions += [r | {"style": a["style"]} for r in a["regions"]] if a.get("style") else a["regions"]
    plan_blurs = _plan_blurs(w, agents)
    if m == "blur":
        regions += plan_blurs
    else:
        for g in groups(w, None, dec):
            if g["source"] == "plan" and g["decision"] == "blur":
                regions += g["regions"]
    return blur_flags, regions


def uses_groups(w: Work) -> bool:
    """Whether grouped decisions, agent flags or flag mode apply (else the render keeps its old
    fingerprint)."""
    return mode(w) == "flag" or bool(decisions.load(w).get("flags")) or bool(agent_flags(w))


def path_of(w: Work) -> Path:
    return w / "review" / "notes.json"
