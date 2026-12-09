"""kit: the upload kit (titles, description with chapters, tags, clip posts, files) as Markdown.

Studio never uploads or posts anything; the kit is for a person to use.
"""

from __future__ import annotations

from ..timeline import fmt_clock, to_program
from ..workdir import Work, read_json
from . import Step, register
from .render import _settings as render_settings


def chapters(w: Work, tl: dict) -> list[tuple[float, str]]:
    out = []
    for c in w.plan.get("chapters") or []:
        if "program_time" in c:
            p = float(c["program_time"])
        elif c.get("card"):
            p = next(
                (i["prog_start"] for i in tl["items"] if i["type"] == "card" and i["name"] == c["card"]), None
            )
        else:
            p = to_program(tl, float(c["source_time"]), c.get("part"))
        if p is not None:
            out.append((p, c["title"]))
    out.sort()
    if out:
        out[0] = (0.0, out[0][1])  # YouTube needs the first chapter at 0:00
    return out


def _run(w: Work) -> None:
    plan = w.plan
    tl = read_json(w / "cut" / "timeline.json")
    yt = plan.get("youtube") or {}
    video = render_settings(w)["file"]
    lines = [
        f"# Upload kit: {plan.get('title') or w.name}",
        "",
        f"Video: `out/{video}` ({fmt_clock(tl['duration'])}), captions: `out/{video.rsplit('.', 1)[0]}.srt`.",
        "Nothing here has been uploaded or posted.",
        "",
    ]
    if yt.get("titles"):
        lines += ["## Title options", ""] + [f"{i}. {t}" for i, t in enumerate(yt["titles"], 1)] + [""]
    ch = chapters(w, tl)
    desc = yt.get("description", "").strip()
    lines += ["## Description", "", "```", desc]
    if ch:
        lines += ["", "Chapters"] + [f"{fmt_clock(p)} {t}" for p, t in ch]
    lines += ["```", ""]
    if yt.get("tags"):
        lines += ["## Tags", "", ", ".join(yt["tags"]), ""]
    clips_doc = w / "clips" / "clips.json"
    if clips_doc.exists():
        lines += ["## Clips", ""]
        for c in read_json(clips_doc)["clips"]:
            lines += [
                f"### {c['name']} ({c['seconds']} s)",
                "",
                "Files: " + ", ".join(f"`clips/{f}`" for f in c["files"]),
                "",
            ]
            if c.get("post"):
                lines += ["```", c["post"], "```", ""]
    thumbs = w / "thumbs" / "thumbnails.json"
    if thumbs.exists():
        lines += (
            ["## Thumbnails", ""]
            + [
                f"- `thumbs/{t['file']}` {t.get('text') or ''}".rstrip()
                for t in read_json(thumbs)["thumbnails"]
            ]
            + [""]
        )
    if plan.get("tweets"):
        lines += ["## Post drafts", ""]
        for t in plan["tweets"]:
            lines += ["```", t if isinstance(t, str) else t.get("text", ""), "```", ""]
    out = w / "kit" / "upload-kit.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines))


register(
    Step(
        name="kit",
        summary="write the upload kit (titles, description, chapters, tags, posts)",
        run=_run,
        inputs=lambda w: [w / "cut" / "timeline.json"],
        optional_inputs=lambda w: [
            w / "plan" / "edit.json",
            w / "clips" / "clips.json",
            w / "thumbs" / "thumbnails.json",
        ],
        outputs=lambda w: [w / "kit" / "upload-kit.md"],
    )
)
