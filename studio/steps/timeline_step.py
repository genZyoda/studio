"""timeline: the plan + transcript + speech -> cut/timeline.json (the contract every later step reads)."""

from __future__ import annotations

from ..timeline import Tighten, build_timeline, words_from_whisper
from ..workdir import Work, read_json, write_json
from . import Step, register


def default_plan(duration: float) -> dict:
    return {
        "version": 1,
        "title": "",
        "program": [{"type": "source", "name": "main", "ranges": [[0, duration]]}],
        "tighten": {"silence": True, "fillers": True},
        "mascot": {"name": None},
        "captions": {"burn": False},
    }


def program_with_cuts(plan: dict) -> list[dict]:
    """The program with plan.cuts (the editor's reasoned cuts) excluded from every source part."""
    cuts = [[c["source_in"], c["source_out"]] for c in plan.get("cuts") or []]
    if not cuts:
        return plan["program"]
    return [
        {**p, "exclude": [*(p.get("exclude") or []), *cuts]} if p.get("type", "source") == "source" else p
        for p in plan["program"]
    ]


def _params(w: Work) -> dict:
    plan = w.plan
    params = {"program": plan.get("program"), "tighten": plan.get("tighten", {})}
    if plan.get("cuts"):  # only when present, so plans without cuts keep their fingerprint
        # Only the times: rewording a cut's `why` must not re-render the video.
        params["cuts"] = [[c["source_in"], c["source_out"]] for c in plan["cuts"]]
    return params


def _run(w: Work) -> None:
    plan = w.plan or default_plan(w.source["duration"])
    t = plan.get("tighten", {})
    tighten = Tighten(
        silence=t.get("silence", True),
        fillers=t.get("fillers", True),
        max_gap=t.get("max_gap", 0.35),
        min_keep=t.get("min_keep", 0.25),
    )
    words = words_from_whisper(read_json(w / "transcript" / "words.json"))
    speech = read_json(w / "cut" / "speech.json")["speech"] if tighten.silence else None
    tl = build_timeline(program_with_cuts(plan), w.source["duration"], words, speech, tighten)
    write_json(w / "cut" / "timeline.json", tl)


register(
    Step(
        name="timeline",
        summary="build the cut (source -> program times) from the plan, speech and words",
        run=_run,
        inputs=lambda w: [
            w / "source.json",
            w / "plan" / "edit.json",
            w / "transcript" / "words.json",
            w / "cut" / "speech.json",
        ],
        outputs=lambda w: [w / "cut" / "timeline.json"],
        params=_params,
    )
)
