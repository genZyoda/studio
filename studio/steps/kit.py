"""kit: the upload kit (titles, description with chapters, tags, clip posts, files) as Markdown.

Studio never uploads or posts anything; the kit is for a person to use. Next to upload-kit.md it
writes kit.json (the same, structured, for the review page) and, once a thumbnail is picked on the
review page, kit/thumbnail.jpg.
"""

from __future__ import annotations

import shutil

from .. import cap
from ..decisions import chosen_thumbnail
from ..timeline import fmt_clock, to_program
from ..workdir import Work, read_json, write_json
from . import Step, register
from .render import _settings as render_settings


def chapters(w: Work, tl: dict) -> list[tuple[float, str]]:
    out = []
    # Cap's own chapters are the first draft when the plan says nothing about chapters; a plan's
    # explicit empty list means "no chapters" (YouTube needs three or more), so it stays empty.
    planned = w.plan.get("chapters")
    for c in planned if planned is not None else cap.chapters(w):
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
    desc = yt.get("description", "").strip() or cap.description(w)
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
    thumbs_doc = w / "thumbs" / "thumbnails.json"
    thumbs = read_json(thumbs_doc)["thumbnails"] if thumbs_doc.exists() else []
    picked = chosen_thumbnail(w, thumbs)
    kit_thumb = w / "kit" / "thumbnail.jpg"
    if picked:
        kit_thumb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(w / "thumbs" / picked["file"], kit_thumb)
        lines += [
            "## Thumbnail",
            "",
            f"`kit/thumbnail.jpg` (picked on the review page: `thumbs/{picked['file']}`"
            + (f', "{picked["text"]}")' if picked.get("text") else ")"),
            "",
        ]
    elif thumbs:
        kit_thumb.unlink(missing_ok=True)
        lines += (
            ["## Thumbnails (none picked yet: pick one in `studio review`)", ""]
            + [f"- `thumbs/{t['file']}` {t.get('text') or ''}".rstrip() for t in thumbs]
            + [""]
        )
    if plan.get("tweets"):
        lines += ["## Post drafts", ""]
        for t in plan["tweets"]:
            lines += ["```", t if isinstance(t, str) else t.get("text", ""), "```", ""]
    out = w / "kit" / "upload-kit.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines))
    write_json(
        w / "kit" / "kit.json",
        {
            "title": plan.get("title") or "",
            "titles": list(yt.get("titles") or []),
            "description": desc,
            "chapters": [{"t": round(p, 2), "title": t} for p, t in ch],
            "tags": list(yt.get("tags") or []),
            "posts": [t if isinstance(t, str) else t.get("text", "") for t in plan.get("tweets") or []],
            "thumbnail": picked["file"] if picked else None,
            "video": f"out/{video}",
            "duration": tl["duration"],
        },
    )


def _picked_image(w: Work) -> list:
    """The picked thumbnail's picture, so redrawing it (same list, new pixels) refreshes
    kit/thumbnail.jpg. Nothing before a pick, so other review choices leave the kit as it is."""
    doc = w / "thumbs" / "thumbnails.json"
    picked = chosen_thumbnail(w, read_json(doc)["thumbnails"]) if doc.exists() else None
    return [w / "thumbs" / picked["file"]] if picked else []


def _params(w: Work) -> dict | None:
    """Only the picked thumbnail, and only once there is one (so other review choices, and work
    folders from before the review page, leave the kit as it is)."""
    doc = w / "thumbs" / "thumbnails.json"
    picked = chosen_thumbnail(w, read_json(doc)["thumbnails"]) if doc.exists() else None
    return {"thumbnail": picked} if picked else None


register(
    Step(
        name="kit",
        summary="write the upload kit (titles, description, chapters, tags, posts)",
        run=_run,
        inputs=lambda w: [w / "cut" / "timeline.json"],
        optional_inputs=lambda w: [
            w.plan_path,
            w / "clips" / "clips.json",
            w / "thumbs" / "thumbnails.json",
            w / "cap" / "cap.json",
            *_picked_image(w),
        ],
        outputs=lambda w: [w / "kit" / "upload-kit.md"],
        params=_params,
    )
)
