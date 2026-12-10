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

from .. import encoders, heavy, media
from ..decisions import dropped_clips
from ..subtitles import corrected, cues, to_ass
from ..timeline import map_range, program_words, segments, words_from_whisper
from ..workdir import Work, file_fingerprint, fingerprint, read_json, write_json
from . import Step, register
from .captions import replacements
from .render import FPS, _mask, _part_spans, bubble_geometry, build_graph, privacy_boxes
from .render import _settings as render_settings

# A vertical clip with the speaker's camera (and no mascot): the face sits large in the band above
# the screen instead of as a small bubble inside it, so it covers neither the screen nor the captions.
#   0..FACE_Y            free (phone apps draw their own top bar here)
#   FACE_Y..+FACE_H      the face, centred, in a 4:3 window: wider than the bubble's square, so a
#                        speaker who leans to one side stays in it
#   SCREEN_Y..+608       the screen, full width
#   bottom 430 px        captions sit just above it (margin_v), clear of the apps' own controls
VW, VH = 1080, 1920
FACE_W, FACE_H, FACE_Y = 600, 450, 140
SCREEN_H = 608  # 1080 wide at 16:9
SCREEN_Y = FACE_Y + FACE_H + 40
CAPTION_MARGIN = 430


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


def camera_vertical(w: Work) -> bool:
    """Vertical clips get the camera layout: the camera shows throughout and no mascot does."""
    st = render_settings(w)
    return bool(st.get("camera")) and not st["mascot"]


def sub_timeline(tl: dict, a: float, b: float) -> dict:
    """The program seconds [a, b) of a timeline as a timeline of their own, starting at 0."""
    items = []
    for item in tl["items"]:
        if item["type"] == "card":
            lo, hi = max(a, item["prog_start"]), min(b, item["prog_start"] + item["duration"])
            if hi - lo > 1e-6:
                items.append({**item, "prog_start": round(lo - a, 6), "duration": round(hi - lo, 6)})
            continue
        segs = []
        for s in item["segments"]:
            p0 = s["prog_start"]
            lo, hi = max(a, p0), min(b, p0 + s["src_end"] - s["src_start"])
            if hi - lo > 1e-6:
                segs.append(
                    {
                        "src_start": round(s["src_start"] + lo - p0, 6),
                        "src_end": round(s["src_start"] + hi - p0, 6),
                        "prog_start": round(lo - a, 6),
                    }
                )
        if segs:
            items.append({**item, "segments": segs})
    return {**tl, "duration": round(b - a, 6), "items": items}


def _fmt() -> str:
    """The last filters before encoding: yuv420p, then a GPU upload if the encoder needs one."""
    return ",".join(x for x in ("format=yuv420p", encoders.h264().upload_filter()) if x)


def vertical_camera_cmd(w: Work, video, a: float, b: float, ass, work_dir) -> list[str]:
    """ffmpeg for a 9:16 clip laid out with the face above the screen.

    The screen and the camera are cut again from the source for just these seconds, by the same
    graph the master's render uses (same blurs, same frames, so the face stays in sync); the sound
    is the master's own, already levelled.
    """
    tl = sub_timeline(read_json(w / "cut" / "timeline.json"), a, b)
    st = {**render_settings(w), "width": VW, "height": SCREEN_H, "camera_box": (FACE_W, FACE_H)}
    inputs, graph, n = build_graph(w, tl, st, privacy_boxes(w, st), work_dir)
    layout = w.source.get("camera_layout", {})
    _, _, s0, r0 = bubble_geometry(layout, 1920, 1080)  # keep the master bubble's corner shape
    mask = _mask(w, FACE_W, max(int(round(r0 * FACE_H / s0)), 1), FACE_H)
    dur = b - a
    inputs += ["-ss", f"{a:.3f}", "-t", f"{dur:.3f}", "-i", str(video)]
    inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 1:.4f}", "-i", str(mask)]
    on = media.between(_part_spans(tl, None))
    graph += (
        ";[base]split[bgs][fg]"
        # A soft, darkened blow-up of the screen behind everything (made small first: it's blurred anyway).
        f";[bgs]scale=-2:480,crop=270:480,boxblur=6:2,scale={VW}:{VH},eq=brightness=-0.08,setsar=1[bg]"
        f";[bg][fg]overlay=0:{SCREEN_Y}[v1]"
        f";[cam]format=yuva420p[cv];[{n + 1}:v]format=gray,scale={FACE_W}:{FACE_H}[ck]"
        ";[cv][ck]alphamerge=shortest=1[face]"
        f";[v1][face]overlay=x=(W-w)/2:y={FACE_Y}:shortest=0:eof_action=pass:enable='{on}'[v2]"
        f";[v2]subtitles=filename='{media.esc_filter_path(ass)}',{_fmt()}[vout]"
    )
    script = work_dir / "graph-9x16.txt"
    script.write_text(graph)
    return media.ff(
        *encoders.h264().global_args(),
        *inputs,
        "-/filter_complex",
        str(script),
        "-map",
        "[vout]",
        "-map",
        f"{n}:a",
        "-t",
        f"{dur:.3f}",
        "-r",
        str(FPS),
        *encoders.h264().args("8M"),
        "-c:a",
        media.aac_encoder(),
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
    )


def _run(w: Work) -> None:
    tl = read_json(w / "cut" / "timeline.json")
    video = w / "out" / render_settings(w)["file"]
    words = program_words(tl, words_from_whisper(read_json(w / "transcript" / "words.json")))
    cdir = w / "clips"
    cdir.mkdir(parents=True, exist_ok=True)
    burned = render_settings(w)["burn_captions"]  # the master already carries captions
    vertical_cam = camera_vertical(w)
    try:
        doc = read_json(cdir / "clips.json")
        # Dropped clips stay listed under "parked", so keeping one again reuses its files.
        before = {c["name"]: c for c in list(doc.get("parked") or []) + list(doc["clips"])}
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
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
        if vertical_cam:
            # On the frame grid, so the screen and camera re-cut for the 9:16 clip land on exactly the
            # master's frames (its cut points are all on it) and the face can't drift off the sound.
            a, b = round(a * FPS) / FPS, round(b * FPS) / FPS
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
                **({"layout": "camera-above-4x3"} if vertical_cam else {}),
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
        subs_h = ",".join(x for x in (subs_h, encoders.h264().upload_filter()) if x)
        heavy.run(
            media.ff(
                *encoders.h264().global_args(),
                "-ss",
                f"{a:.3f}",
                "-t",
                f"{b - a:.3f}",
                "-i",
                str(video),
                "-vf",
                subs_h,
                *encoders.h264().args("8M"),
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
        if c.get("vertical", True) and vertical_cam:
            ass_v = cdir / f"{name}-9x16.ass"
            ass_v.write_text(to_ass(cs, VW, VH, font_size=70, margin_v=CAPTION_MARGIN, offset=a))
            out_v = cdir / f"{name}-9x16.mp4"
            work_dir = cdir / ".work" / name
            work_dir.mkdir(parents=True, exist_ok=True)
            heavy.run([*vertical_camera_cmd(w, video, a, b, ass_v, work_dir), str(out_v)], w.log("clips"))
            item["files"].append(out_v.name)
        elif c.get("vertical", True):
            ass_v = cdir / f"{name}-9x16.ass"
            ass_v.write_text(to_ass(cs, 1080, 1920, font_size=70, margin_v=430, offset=a))
            out_v = cdir / f"{name}-9x16.mp4"
            vf = (
                "split[bg][fg];[bg]scale=-2:1920,crop=1080:1920,boxblur=24:2,eq=brightness=-0.08[b];"
                "[fg]scale=1080:-2[f];[b][f]overlay=0:(H-h)/2-120"
                + ("" if burned else f",subtitles=filename='{media.esc_filter_path(ass_v)}'")
                + ("," + encoders.h264().upload_filter() if encoders.h264().upload_filter() else "")
            )
            heavy.run(
                media.ff(
                    *encoders.h264().global_args(),
                    "-ss",
                    f"{a:.3f}",
                    "-t",
                    f"{b - a:.3f}",
                    "-i",
                    str(video),
                    "-filter_complex",
                    vf,
                    *encoders.h264().args("8M"),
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
    gone = {_name(c, i) for i, c in enumerate(_all_clips(w))} - {x["name"] for x in index}
    _park(cdir, gone)
    parked = [before[n] for n in sorted(gone) if n in before and before[n].get("key")]
    write_json(cdir / "clips.json", {"clips": index, **({"parked": parked} if parked else {})})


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
            # Only when it applies, so clips without the camera layout keep their fingerprint.
            **({"vertical": "camera-above-4x3"} if camera_vertical(w) else {}),
        },
        heavy=True,
        need_gb=2.0,
        enabled=lambda w: bool(_all_clips(w)),
    )
)
