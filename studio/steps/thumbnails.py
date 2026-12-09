"""thumbnails: frames from the finished video, optionally with a short line of text.

plan.thumbnails: [{"source_time": 650.0, "part": "body", "text": "Short line"}]
Without a list, three frames are taken at 20 %, 50 % and 80 % of the video.
"""

from __future__ import annotations

from .. import heavy, media
from ..timeline import to_program
from ..workdir import Work, read_json, write_json
from . import Step, register
from .render import _settings as render_settings


def _list(w: Work) -> list[dict]:
    return list(w.plan.get("thumbnails") or [])


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    video = w / "out" / render_settings(w)["file"]
    tdir = w / "thumbs"
    tdir.mkdir(parents=True, exist_ok=True)
    wanted = _list(w) or [{"program_time": tl["duration"] * f} for f in (0.2, 0.5, 0.8)]
    out = []
    for i, t in enumerate(wanted, 1):
        if "program_time" in t:
            p = float(t["program_time"])
        else:
            p = to_program(tl, float(t["source_time"]), t.get("part"))
        if p is None:
            continue
        vf = "scale=1280:720"
        if t.get("text"):
            tf = tdir / f"thumb{i:02d}.txt"
            tf.write_text(t["text"])
            vf += (
                f",drawbox=y=ih*0.70:w=iw:h=ih*0.30:color=black@0.55:t=fill,"
                f"drawtext=fontfile='{media.esc_filter_path(media.font())}':textfile='{media.esc_filter_path(tf)}':"
                "expansion=none:fontcolor=white:fontsize=64:x=48:y=h*0.70+(h*0.30-th)/2"
            )
        jpg = tdir / f"thumb{i:02d}.jpg"
        heavy.run(
            media.ff("-ss", f"{p:.3f}", "-i", str(video), "-frames:v", "1", "-vf", vf, "-q:v", "2", str(jpg)),
            w.log("thumbnails"),
        )
        out.append({"file": jpg.name, "program_time": round(p, 2), "text": t.get("text", "")})
    write_json(tdir / "thumbnails.json", {"thumbnails": out})


register(
    Step(
        name="thumbnails",
        summary="grab thumbnail frames from the finished video",
        run=_run,
        inputs=lambda w: [w / "out" / render_settings(w)["file"], w / "cut" / "timeline.json"],
        outputs=lambda w: [w / "thumbs" / "thumbnails.json"],
        params=_list,
    )
)
