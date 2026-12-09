"""thumbnails: frames from the finished video, optionally with a short line of text.

plan.thumbnails: [{"source_time": 650.0, "part": "body", "text": "Short line"}]
Without a list, three frames are taken at 20 %, 50 % and 80 % of the video.

With the speaker's camera as the presenter (and no mascot), the face is drawn large, from the
camera at that moment, in the bubble's corner and over it, and the text sits in a band at the top
(at the bottom when the bubble is at the top), so it never covers the face.
"""

from __future__ import annotations

from pathlib import Path

from .. import heavy, media
from ..timeline import to_program, to_source
from ..workdir import Work, read_json, write_json
from . import Step, register
from .clips import camera_vertical
from .render import _mask, bubble_geometry, camera_crop
from .render import _settings as render_settings

TW, TH = 1280, 720
FACE = 440


def _list(w: Work) -> list[dict]:
    return list(w.plan.get("thumbnails") or [])


def face_box(layout: dict) -> tuple[int, int, int, int]:
    """(x, y, side, radius) of the big face on a TW x TH thumbnail: it takes the corner (or edge
    centre) the bubble sits in, a pixel past the bubble's own edges, at least FACE and always a little
    bigger than the bubble, with corners no rounder than the bubble's, so the small bubble already in
    the frame is covered whole."""
    bx, by, side, radius = bubble_geometry(layout, TW, TH)
    size = min(max(FACE, side + 4), TH) // 2 * 2

    def place(where: str, start: int, length: int, near: str) -> int:
        if where == near:
            pos = start - 1
        elif where == "center":
            pos = start + (side - size) // 2
        else:
            pos = start + side + 1 - size
        return min(max(pos, 0), length - size)

    x = place(layout.get("x", "right"), bx, TW, "left")
    y = place(layout.get("y", "bottom"), by, TH, "top")
    return x, y, size, max(radius - 2, 1)


BAND = 0.30  # the text band's share of the height


def face_fits(layout: dict) -> bool:
    """The big face leaves the text band clear: the bubble sits at the top or bottom (one centred top
    to bottom leaves no band), and is small enough that the face covering it stops short of the band."""
    y = layout.get("y", "bottom")
    if y == "center":
        return False
    _, fy, size, _ = face_box(layout)
    return fy + size <= TH * (1 - BAND) if y == "top" else fy >= TH * BAND


def big_face(w: Work) -> bool:
    """Thumbnails show the face large: the camera presents throughout (no mascot), and it fits."""
    return camera_vertical(w) and face_fits(w.source.get("camera_layout") or {})


def _inputs(w: Work) -> list[Path]:
    ins = [w / "out" / render_settings(w)["file"], w / "cut" / "timeline.json"]
    if big_face(w):
        ins.append(Path(w.source["camera"]))
    return ins


def _params(w: Work) -> object:
    # The layout is in the fingerprint only when it applies, so other videos keep theirs.
    return {"list": _list(w), "face": "large-in-corner"} if big_face(w) else _list(w)


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    video = w / "out" / render_settings(w)["file"]
    tdir = w / "thumbs"
    tdir.mkdir(parents=True, exist_ok=True)
    wanted = _list(w) or [{"program_time": tl["duration"] * f} for f in (0.2, 0.5, 0.8)]
    face = big_face(w)
    if face:
        fx, fy, fs, fr = face_box(w.source.get("camera_layout", {}))
        face_mask = _mask(w, fs, fr)
    out = []
    for i, t in enumerate(wanted, 1):
        if "program_time" in t:
            p = float(t["program_time"])
        else:
            p = to_program(tl, float(t["source_time"]), t.get("part"))
        if p is None:
            continue
        src_t = to_source(tl, p) if face else None
        # The text's band: away from a big face (top, unless the bubble is at the top), else the bottom.
        top_face = (w.source.get("camera_layout") or {}).get("y") == "top"
        band = 0.0 if src_t is not None and not top_face else 1 - BAND
        vf = f"scale={TW}:{TH}"
        if t.get("text"):
            tf = tdir / f"thumb{i:02d}.txt"
            tf.write_text(t["text"])
            vf += (
                f",drawbox=y=ih*{band}:w=iw:h=ih*{BAND}:color=black@0.55:t=fill,"
                f"drawtext=fontfile='{media.esc_filter_path(media.font())}':textfile='{media.esc_filter_path(tf)}':"
                f"expansion=none:fontcolor=white:fontsize=64:x=48:y=h*{band}+(h*{BAND}-th)/2"
            )
        jpg = tdir / f"thumb{i:02d}.jpg"
        if src_t is None:
            cmd = media.ff(
                "-ss", f"{p:.3f}", "-i", str(video), "-frames:v", "1", "-vf", vf, "-q:v", "2", str(jpg)
            )
        else:
            cw, ch = camera_crop(*w.source["camera_size"], fs, fs)
            graph = (
                # Every input's one frame at time 0: the camera is variable-rate, and its first frame
                # landing after the master's would let overlay pass the master through without it.
                f"[0:v]setpts=0,{vf}[bg];[1:v]setpts=0,crop={cw}:{ch},scale={fs}:{fs}:flags=lanczos,"
                f"format=yuva420p[cv];[2:v]setpts=0,format=gray,scale={fs}:{fs}[ck];[cv][ck]alphamerge[face]"
                f";[bg][face]overlay=x={fx}:y={fy}"
            )
            cmd = media.ff(
                "-ss", f"{p:.3f}", "-i", str(video),
                "-ss", f"{src_t:.3f}", "-i", str(w.source["camera"]),
                "-i", str(face_mask),
                "-filter_complex", graph, "-frames:v", "1", "-q:v", "2", str(jpg),
            )  # fmt: skip
        heavy.run(cmd, w.log("thumbnails"))
        out.append(
            {
                "file": jpg.name,
                "program_time": round(p, 2),
                "text": t.get("text", ""),
                "face": src_t is not None,
            }
        )
    write_json(tdir / "thumbnails.json", {"thumbnails": out})


register(
    Step(
        name="thumbnails",
        summary="grab thumbnail frames from the finished video",
        run=_run,
        inputs=_inputs,
        outputs=lambda w: [w / "thumbs" / "thumbnails.json"],
        params=_params,
    )
)
