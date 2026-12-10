"""`studio export`: gather what gets uploaded into export/, and refuse while a privacy flag is open.

Nothing is uploaded: export/ is a folder on this machine holding the finished video and its captions,
the picked thumbnail, the kept clips and the upload kit, ready for the owner to upload by hand.

It refuses, saying why, while:
- any privacy decision in the cut is undecided (studio.privacy_groups), or
- the video doesn't include the latest decisions yet (a step `studio make` would redo), or
- there is no rendered video.
"""

from __future__ import annotations

import json
import os
import shutil

from . import privacy_groups
from .timeline import fmt_clock
from .workdir import Work, read_json


def blockers(w: Work) -> list[str]:
    from .review_page import _step_states

    out = []
    done = w.done_file("render")
    outs = (read_json(done, {}).get("outputs") or []) if done.exists() else []
    if not outs or not (w / outs[0]).exists():
        out.append("there is no rendered video yet: run studio make")
    if (w / "privacy" / "flags.json").exists() or privacy_groups.agent_flags(w):
        open_ = privacy_groups.undecided(w)
        if open_:
            first = ", ".join(
                f"{g['title']}" + (f" ({fmt_clock(g['prog'])})" if g.get("prog") is not None else "")
                for g in open_[:3]
            )
            more = f" and {len(open_) - 3} more" if len(open_) > 3 else ""
            out.append(
                f"{len(open_)} privacy flag{'s are' if len(open_) != 1 else ' is'} undecided: {first}{more}. "
                "Decide each one (blur or keep) on the review page"
            )
    elif not (w.plan.get("privacy") or {}).get("skip"):
        out.append("there is no privacy scan yet: run studio make")
    stale = _step_states(w)
    if stale:
        out.append(f"the video doesn't include your latest decisions ({', '.join(stale)}): run studio make")
    return out


def _copy(src, dest) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def run(w: Work) -> list:
    why = blockers(w)
    if why:
        raise SystemExit("studio export: not yet.\n- " + "\n- ".join(why))
    ex = w / "export"
    if ex.exists():
        shutil.rmtree(ex)
    ex.mkdir()
    os.chmod(ex, 0o700)
    done = read_json(w.done_file("render"))
    video = w / done["outputs"][0]
    files = [video, video.with_suffix(".srt")]
    for p in (w / "kit" / "upload-kit.md", w / "kit" / "thumbnail.jpg"):
        files.append(p)
    copied = []
    for f in files:
        if f.exists():
            _copy(f, ex / f.name)
            copied.append(ex / f.name)
    clips = read_json(w / "clips" / "clips.json", {"clips": []}).get("clips", [])
    for c in clips:
        for shape in ("16x9", "9x16"):
            f = w / "clips" / f"{c['name']}-{shape}.mp4"
            if f.exists():
                _copy(f, ex / "clips" / f.name)
                copied.append(ex / "clips" / f.name)
    decided = {g["id"]: g["decision"] for g in privacy_groups.groups(w)}
    (ex / "privacy-decisions.json").write_text(json.dumps({"decisions": decided}, indent=2) + "\n")
    print(f"Exported {len(copied)} files to {ex} (nothing was uploaded).")
    return copied
