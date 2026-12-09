"""clips: short social clips cut from the finished video, captions burned in, 16:9 and 9:16.

Each clip in plan.clips names its moment in SOURCE seconds (so it survives re-cuts):
  {"name": "teaser", "source_in": 640.0, "source_out": 655.0, "part": "body",
   "post": "suggested post text", "vertical": true}

A clip dropped on the review page is not cut: its files move to clips/dropped/ (and come back,
without re-encoding, if it is kept again). A clip whose moment, captions and source video haven't
changed is reused rather than encoded again.
"""

from __future__ import annotations

import json
import re
import shutil

from .. import heavy, media
from ..decisions import dropped_clips
from ..subtitles import corrected, cues, to_ass
from ..timeline import map_range, program_words, segments, words_from_whisper
from ..workdir import Work, file_fingerprint, fingerprint, read_json, write_json
from . import Step, register
from .captions import replacements
from .render import _settings as render_settings


def _all_clips(w: Work) -> list[dict]:
    return list(w.plan.get("clips") or [])


def _clips(w: Work) -> list[tuple[int, dict]]:
    """(index in the plan, clip) for every clip not dropped on the review page."""
    dropped = dropped_clips(w)
    return [(i, c) for i, c in enumerate(_all_clips(w)) if c_name(c, i) not in dropped]


def c_name(c: dict, i: int) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", str(c.get("name") or "").lower()).strip("-")[:300].strip("-")
    return name or f"clip{i + 1}"


_name = c_name


def _files(cdir, name: str) -> list:
    return [cdir / f"{name}-{shape}.{ext}" for shape in ("16x9", "9x16") for ext in ("mp4", "ass")]


def _park(cdir, names: set[str]) -> None:
    """Move the files of clips no longer cut to clips/dropped/ (kept, so a change of mind is free)."""
    park = cdir / "dropped"
    for name in names:
        for f in _files(cdir, name):
            if f.exists():
                park.mkdir(exist_ok=True)
                f.replace(park / f.name)


def _first_part(tl: dict, a: float, b: float) -> str | None:
    """The first part (in program order) that uses these source seconds.

    The same moment can be in the cut twice (a hook that reappears in the body); without this, a
    clip would stretch from the hook to the body.
    """
    for s in segments(tl):
        if min(b, s["src_end"]) > max(a, s["src_start"]):
            return s["part"]
    return None


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    video = w / "out" / render_settings(w)["file"]
    words = program_words(tl, words_from_whisper(read_json(w / "transcript" / "words.json")))
    cdir = w / "clips"
    cdir.mkdir(parents=True, exist_ok=True)
    burned = render_settings(w)["burn_captions"]  # the master already carries captions
    try:
        before = {c["name"]: c for c in read_json(cdir / "clips.json")["clips"]}
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        before = {}
    video_fp = file_fingerprint(video)
    index = []
    for i, c in _clips(w):
        name = _name(c, i)
        part = c.get("part") or _first_part(tl, float(c["source_in"]), float(c["source_out"]))
        spans = map_range(tl, float(c["source_in"]), float(c["source_out"]), part)
        if not spans:
            print(f"[studio] clips: {name} is not in the cut, skipping")
            continue
        a, b = spans[0][0], spans[-1][1]
        clip_words = [x for x in words if x.start >= a - 0.05 and x.end <= b + 0.05]
        cs = corrected(cues(clip_words, max_chars=28, max_dur=2.4), replacements(w))
        key = fingerprint(
            [],
            {
                "video": video_fp,
                "a": round(a, 3),
                "b": round(b, 3),
                "vertical": c.get("vertical", True),
                "burned": burned,
                "cues": json.dumps([(x.start, x.end, x.text) for x in cs]),
            },
        )
        old = before.get(name)
        if old and old.get("key") == key:
            for f in old.get("files") or []:
                parked = cdir / "dropped" / f
                if not (cdir / f).exists() and parked.exists():
                    shutil.move(str(parked), cdir / f)
            files = old.get("files") or []
            if files and all((cdir / f).exists() for f in files):
                index.append({**old, "post": c.get("post", "")})
                print(f"[studio] clips: {name} unchanged, reused")
                continue
        ass_h = cdir / f"{name}-16x9.ass"
        ass_h.write_text(to_ass(cs, 1920, 1080, font_size=64, offset=a))
        out_h = cdir / f"{name}-16x9.mp4"
        subs_h = "null" if burned else f"subtitles=filename='{media.esc_filter_path(ass_h)}'"
        heavy.run(
            media.ff(
                "-ss",
                f"{a:.3f}",
                "-t",
                f"{b - a:.3f}",
                "-i",
                str(video),
                "-vf",
                subs_h,
                "-c:v",
                "h264_videotoolbox",
                "-b:v",
                "8M",
                "-c:a",
                media.aac_encoder(),
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                str(out_h),
            ),
            w.log("clips"),
        )
        item = {
            "name": name,
            "program_in": round(a, 2),
            "program_out": round(b, 2),
            "seconds": round(b - a, 1),
            "post": c.get("post", ""),
            "files": [out_h.name],
            "key": key,
        }
        if c.get("vertical", True):
            ass_v = cdir / f"{name}-9x16.ass"
            ass_v.write_text(to_ass(cs, 1080, 1920, font_size=70, margin_v=430, offset=a))
            out_v = cdir / f"{name}-9x16.mp4"
            vf = (
                "split[bg][fg];[bg]scale=-2:1920,crop=1080:1920,boxblur=24:2,eq=brightness=-0.08[b];"
                "[fg]scale=1080:-2[f];[b][f]overlay=0:(H-h)/2-120"
                + ("" if burned else f",subtitles=filename='{media.esc_filter_path(ass_v)}'")
            )
            heavy.run(
                media.ff(
                    "-ss",
                    f"{a:.3f}",
                    "-t",
                    f"{b - a:.3f}",
                    "-i",
                    str(video),
                    "-filter_complex",
                    vf,
                    "-c:v",
                    "h264_videotoolbox",
                    "-b:v",
                    "8M",
                    "-c:a",
                    media.aac_encoder(),
                    "-b:a",
                    "160k",
                    "-movflags",
                    "+faststart",
                    str(out_v),
                ),
                w.log("clips"),
            )
            item["files"].append(out_v.name)
        index.append(item)
    _park(cdir, {_name(c, i) for i, c in enumerate(_all_clips(w))} - {x["name"] for x in index})
    write_json(cdir / "clips.json", {"clips": index})


register(
    Step(
        name="clips",
        summary="cut social clips (16:9 and 9:16) with burned captions",
        run=_run,
        inputs=lambda w: [
            w / "out" / render_settings(w)["file"],
            w / "cut" / "timeline.json",
            w / "transcript" / "words.json",
        ],
        outputs=lambda w: [w / "clips" / "clips.json"],
        params=lambda w: {
            "clips": [c for _i, c in _clips(w)],
            "burned": render_settings(w)["burn_captions"],
            "replace": replacements(w),
        },
        heavy=True,
        need_gb=2.0,
        enabled=lambda w: bool(_all_clips(w)),
    )
)
