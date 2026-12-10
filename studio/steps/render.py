"""render: the finished video in ONE ffmpeg pass, encoded on the GPU when there is one
(VideoToolbox, NVENC, Quick Sync or VA-API; else x264, see encoders.py).

The graph, per part of the program:
  screen (seeked to the part) -> 30 fps on the source clock -> privacy blurs, each switched on
  only between its times (delogo, so the hidden pixels are replaced, not just softened)
  -> keep only the cut's seconds -> fit 1920x1080
then cards and parts are concatenated, the mascot track (or, with no mascot, the speaker's own
camera, cut the same way) is laid over the camera spot through a rounded mask, captions are burned in if the plan asks, and the program audio is
loudness-normalised (two-pass numbers from the audio step) and muxed.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .. import config, encoders, heavy, media
from ..privacy import blur_boxes, decide
from ..timeline import normalize
from ..workdir import Work, read_json, write_json
from . import Step, register
from .mascot import mascot_conf, mascot_enabled, mascot_mode, mascot_name

W, H, FPS = 1920, 1080, 30


def _camera_available(w: Work) -> bool:
    cam = w.source.get("camera")
    return bool(
        cam
        and Path(cam).exists()
        and w.source.get("camera_size")
        and not (w.source.get("camera_layout") or {}).get("hidden")
        and w.plan.get("camera", True) is not False
    )


def bubble(w: Work) -> str | None:
    """What sits in the camera bubble: the mascot, else the speaker's own camera (`mascot: "none"`
    or no mascot named), unless the recording has no camera, Cap hid it, or `plan.camera` is false."""
    if mascot_enabled(w):
        return "mascot"
    return "camera" if _camera_available(w) else None


def no_bubble_reason(w: Work) -> str | None:
    """Why nobody presents from the bubble, when it is empty by accident rather than by choice."""
    if bubble(w) or w.plan.get("camera", True) is False:
        return None
    cam = w.source.get("camera")
    if not cam or not w.source.get("camera_size"):
        why = "this recording has no camera track"
    elif not Path(cam).exists():
        why = f"the camera file is missing ({cam})"
    elif (w.source.get("camera_layout") or {}).get("hidden"):
        why = "the camera is hidden in the recording's own layout"
    else:
        return None
    name = mascot_name(w)
    if name:  # a mascot is named, but its mode needs the camera (liveportrait)
        return f"{why}, which the mascot {name!r} needs in {mascot_mode(w)} mode, so the video has no presenter bubble (try --mascot-mode lipsync)"
    return f"{why}, so the video has no presenter bubble (add a mascot with --mascot NAME to have one)"


def camera_beside_mascot(w: Work) -> bool:
    """The mascot shows on some parts only (`mascot.parts`): the camera fills the bubble on the rest."""
    parts = mascot_conf(w.plan).get("parts")
    if not parts or not mascot_enabled(w) or not _camera_available(w):
        return False
    return any(
        p.get("type", "source") == "source" and p.get("name") not in parts
        for p in w.plan.get("program") or []
    )


def _settings(w: Work) -> dict:
    out = w.plan.get("output", {})
    shown = bubble(w)
    st = {
        "width": out.get("width", W),
        "height": out.get("height", H),
        "bitrate": out.get("video_bitrate", "10M"),
        "burn_captions": bool((w.plan.get("captions") or {}).get("burn", False)),
        "pending": (w.plan.get("privacy") or {}).get("pending", "blur"),
        "manual": (w.plan.get("privacy") or {}).get("manual", []),
        "mascot": shown == "mascot",
        "file": out.get("file", "video.mp4"),
    }
    # Grouped privacy decisions, agent flags or flag mode: the exact blur boxes are the
    # fingerprint (only then, so other work folders keep theirs).
    from .. import privacy_groups

    if privacy_groups.uses_groups(w):
        st["privacy_mode"] = privacy_groups.mode(w)
        st["blurs"] = privacy_boxes(w, st) if (w / "privacy" / "flags.json").exists() else None
    # Set only when the camera shows, so renders without a bubble keep their fingerprint. A
    # recording with a camera and no mascot (or a partial one) does re-render, now with it.
    if shown == "camera" or camera_beside_mascot(w):
        st["camera"] = True
    # Set only when the plan has overlays, so other work folders keep their fingerprint.
    if w.plan.get("overlays"):
        st["overlays"] = w.plan["overlays"]
    return st


def bubble_geometry(layout: dict, width: int, height: int) -> tuple[int, int, int, int]:
    """(x, y, side, radius) of the camera bubble, matching Cap's layout settings."""
    side = int(round(height * float(layout.get("size", 30.0)) / 88 / 2) * 2)
    margin = int(round(height * 0.045))
    x = {"left": margin, "center": (width - side) // 2}.get(layout.get("x", "right"), width - side - margin)
    y = {"top": margin, "center": (height - side) // 2}.get(layout.get("y", "bottom"), height - side - margin)
    radius = int(side * 0.5 * min(float(layout.get("rounding", 100.0)), 100.0) / 100 * 0.45)
    return x, y, side, max(radius, 1)


def camera_crop(cam_w: int, cam_h: int, box_w: int, box_h: int) -> tuple[int, int]:
    """The largest centred piece of a cam_w x cam_h frame with the box's shape (even sizes)."""
    cam_w, cam_h = int(cam_w), int(cam_h)
    h = min(cam_h, cam_w * box_h / box_w)
    return int(h * box_w / box_h) // 2 * 2, int(h) // 2 * 2


def _delogo_chain(boxes: list[dict], t0: float, t1: float) -> list[str]:
    chain = []
    for b in boxes:
        spans = [(a, c) for a, c in b["spans"] if c > t0 and a < t1]
        if not spans:
            continue
        on = media.between(spans)
        chain.append(f"delogo=x={b['x']}:y={b['y']}:w={b['w']}:h={b['h']}:show=0:enable='{on}'")
        if b.get("style") == "red":
            chain.append(
                f"drawbox=x={b['x']}:y={b['y']}:w={b['w']}:h={b['h']}:color=0xd6283a@0.82:t=fill:enable='{on}'"
            )
    return chain


def build_graph(w: Work, tl: dict, st: dict, boxes: list[dict], card_dir: Path) -> tuple[list[str], str, int]:
    """Returns (input args, filter graph, number of inputs before audio/mascot)."""
    src = w.source
    width, height = st["width"], st["height"]
    inputs: list[str] = []
    chains: list[str] = []
    labels: list[str] = []
    cam_labels: list[str] = []
    idx = 0
    eps = 0.25 / FPS
    cam_side = None
    if st.get("camera"):
        _, _, cam_side, _ = bubble_geometry(src.get("camera_layout", {}), width, height)
        # The bubble is square; a vertical clip's face window has its own size (`camera_box`).
        cam_w, cam_h = st.get("camera_box") or (cam_side, cam_side)
        crop_w, crop_h = camera_crop(*src["camera_size"], cam_w, cam_h)
    for item in tl["items"]:
        if item["type"] == "card":
            n = len(labels)
            lab = f"p{n}"
            dur = item["duration"]
            draw = []
            fnt = media.font()
            for key, size, dy in (("text", 0.075, -0.03), ("subtitle", 0.035, 0.06)):
                if item.get(key):
                    tf = card_dir / f"card{n}-{key}.txt"
                    tf.write_text(item[key])
                    draw.append(
                        f"drawtext=fontfile='{media.esc_filter_path(fnt)}':textfile='{media.esc_filter_path(tf)}':"
                        f"expansion=none:fontcolor={item.get('color', 'white')}:fontsize={int(height * size)}:"
                        f"x=(w-tw)/2:y=(h-th)/2+{int(height * dy)}"
                    )
            bg = item.get("background", "0x111111")
            chains.append(
                f"color=c={bg}:s={width}x{height}:r={FPS}:d={dur:.4f},format=yuv420p"
                + ("," + ",".join(draw) if draw else "")
                + f",setsar=1[{lab}]"
            )
            labels.append(lab)
            if cam_side:
                cam_labels.append(f"c{n}")
                chains.append(
                    f"color=c=black:s={cam_w}x{cam_h}:r={FPS}:d={dur:.4f},format=yuv420p,setsar=1[c{n}]"
                )
            continue
        segs = item["segments"]
        if not segs:
            continue
        s0 = min(s["src_start"] for s in segs)
        s1 = max(s["src_end"] for s in segs)
        start = max(0.0, s0 - media.PRE_ROLL)  # decode a little early: screen recordings are VFR
        # -reinit_filter 0: a size change mid-recording must not rebuild the graph (that restarts
        # fps/select/concat and drops frames); the scale below holds every frame to screen_size.
        inputs += [
            *encoders.h264().decode_args(),
            "-reinit_filter",
            "0",
            *media.seek_args(s0, s1),
            "-i",
            src["screen"],
        ]
        n_frames = sum(round((s["src_end"] - s["src_start"]) * FPS) for s in segs)
        sel = media.any_of([f"between(t,{s['src_start'] - eps:.4f},{s['src_end'] - eps:.4f})" for s in segs])
        # Source time on a fixed 30 fps grid (repeating the last frame across a VFR gap), so the
        # blurs line up with source seconds and every part has exactly its kept length.
        parts = [
            f"[{idx}:v]setpts=PTS+{start:.6f}/TB",
            f"trim=end={s1 + 1:.4f}",  # ends the decode here: select alone keeps reading to EOF
            f"fps={FPS}:start_time={start:.6f}",
            # Blur boxes are in screen_size pixels; hold every frame to that size so they land
            # right even if the recording's size changed partway (a no-op otherwise).
            f"scale={src['screen_size'][0]}:{src['screen_size'][1]}",
        ]
        parts += _delogo_chain(boxes, s0, s1)
        parts += [
            f"select='{sel}'",
            f"setpts=N/({FPS}*TB)",
            "tpad=stop_mode=clone:stop=-1",
            f"trim=end_frame={n_frames}",
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos",
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black",
            "format=yuv420p",
            "setsar=1",
        ]
        lab = f"p{len(labels)}"
        chains.append(",".join(parts) + f"[{lab}]")
        if cam_side:
            # The camera, cut on exactly the same frames as the screen: same seek, same clock,
            # same select, then the centre of the frame at the window's shape, scaled to it.
            inputs += [*encoders.h264().decode_args(), *media.seek_args(s0, s1), "-i", src["camera"]]
            idx += 1
            cam = [
                f"[{idx}:v]setpts=PTS+{start:.6f}/TB",
                f"trim=end={s1 + 1:.4f}",
                f"fps={FPS}:start_time={start:.6f}",
                f"select='{sel}'",
                f"setpts=N/({FPS}*TB)",
                "tpad=stop_mode=clone:stop=-1",
                f"trim=end_frame={n_frames}",
                f"crop={crop_w}:{crop_h}",
                f"scale={cam_w}:{cam_h}:flags=lanczos",
                "format=yuv420p",
                "setsar=1",
            ]
            cam_labels.append(f"c{len(labels)}")
            chains.append(",".join(cam) + f"[c{len(labels)}]")
        labels.append(lab)
        idx += 1
    if not labels:
        raise SystemExit("render: the timeline has nothing to show (no kept seconds and no cards)")
    chains.append("".join(f"[{lab}]" for lab in labels) + f"concat=n={len(labels)}:v=1:a=0[base]")
    if cam_labels:
        chains.append("".join(f"[{lab}]" for lab in cam_labels) + f"concat=n={len(cam_labels)}:v=1:a=0[cam]")
    return inputs, ";".join(chains), idx


def _part_spans(tl: dict, parts: list[str] | None, others: bool = False) -> list[tuple[float, float]]:
    """Program spans of the source parts named in `parts` (every source part when None), or of
    every other source part when `others`."""
    spans = []
    for item in tl["items"]:
        if item["type"] != "source":
            continue
        named = not parts or item["name"] in parts
        if named == others:
            continue
        for s in item["segments"]:
            spans.append((s["prog_start"], s["prog_start"] + s["src_end"] - s["src_start"]))
    return normalize(spans)


def _mask(w: Work, side: int, radius: int, height: int | None = None) -> Path:
    """A rounded-corner mask, side x side (or side x height)."""
    height = height or side
    p = (
        w
        / "render"
        / (f"mask-{side}-{radius}.png" if height == side else f"mask-{side}x{height}-{radius}.png")
    )
    if p.exists():
        return p
    p.parent.mkdir(parents=True, exist_ok=True)
    s2, h2, r2 = side * 2, height * 2, radius * 2
    expr = f"255*lte(pow(max(abs(X-W/2)-(W/2-{r2}),0),2)+pow(max(abs(Y-H/2)-(H/2-{r2}),0),2),{r2 * r2})"
    heavy.run(
        media.ff(
            "-f",
            "lavfi",
            "-i",
            f"color=c=white:s={s2}x{h2}:d=1",
            "-frames:v",
            "1",
            "-vf",
            f"format=gray,geq=lum='{expr}',scale={side}:{height}:flags=area",
            str(p),
        ),
        w.log("render"),
    )
    return p


def overlay_path(w: Work, p: str) -> Path:
    """An overlay's media file: absolute, or relative to the work folder."""
    q = Path(p).expanduser()
    return q if q.is_absolute() else w / q


def overlay_spans(tl: dict, ov: dict) -> tuple[float, float] | None:
    """(start, end) in the finished video of an overlay placed at a source moment."""
    from ..timeline import to_program

    t0 = to_program(tl, float(ov["source_time"]), ov.get("part"))
    if t0 is None:
        return None
    return t0, min(t0 + float(ov.get("duration", 3.0)), float(tl["duration"]))


def overlay_chain(
    w: Work,
    tl: dict,
    st: dict,
    vlast: str,
    nxt: int,
    geom: tuple[int, int, int, int],
    mask_args: list[str],
    rdir: Path,
) -> tuple[list[tuple[list[str], str]], str, int]:
    """Plan `overlays`: a short clip laid over the camera bubble (`video`, `crop`, `clip_in`) and/or
    a line of text on screen (`text`, `position` top/center/bottom), each for `duration` seconds
    from `source_time`. Returns (inputs, graph piece) pairs, the last video label and the next input."""
    x, y, side, radius = geom
    height = st["height"]
    out: list[tuple[list[str], str]] = []
    fnt = media.font()
    for n, ov in enumerate(st.get("overlays") or []):
        span = overlay_spans(tl, ov)
        if not span:
            continue
        t0, t1 = span
        on = media.between([(t0, t1)])
        if ov.get("video"):
            v_idx, k_idx = nxt, nxt + 1
            nxt += 2
            crop = ov.get("crop")
            crop_f = f"crop={crop[2]}:{crop[3]}:{crop[0]}:{crop[1]}," if crop else ""
            clip_in = float(ov.get("clip_in", 0.0))
            ins = ["-i", str(overlay_path(w, ov["video"])), *mask_args, str(_mask(w, side, radius))]
            chain = (
                f";[{v_idx}:v]trim=start={clip_in:.4f}:duration={t1 - t0:.4f},setpts=PTS-STARTPTS+{t0:.4f}/TB,"
                f"fps={FPS},{crop_f}scale={side}:{side},format=yuva420p[ov{n}v]"
                f";[{k_idx}:v]format=gray,scale={side}:{side}[ov{n}k]"
                f";[ov{n}v][ov{n}k]alphamerge[ov{n}]"
                f";[{vlast}][ov{n}]overlay=x={x}:y={y}:shortest=0:eof_action=pass:enable='{on}'[ov{n}o]"
            )
            vlast = f"ov{n}o"
            out.append((ins, chain))
        if ov.get("text"):
            tf = rdir / f"overlay{n}.txt"
            tf.write_text(ov["text"])
            size = int(height * float(ov.get("size", 0.055)))
            ypos = {"top": f"{int(height * 0.08)}", "center": "(h-th)/2"}.get(
                ov.get("position", "bottom"), f"h-th-{int(height * 0.12)}"
            )
            chain = (
                f";[{vlast}]drawtext=fontfile='{media.esc_filter_path(fnt)}':textfile='{media.esc_filter_path(tf)}':"
                f"expansion=none:fontcolor={ov.get('color', 'white')}:fontsize={size}:"
                f"box=1:boxcolor={ov.get('background', '0x0b1024@0.85')}:boxborderw={int(size * 0.45)}:"
                f"x=(w-tw)/2:y={ypos}:enable='{on}'[ov{n}t]"
            )
            vlast = f"ov{n}t"
            out.append(([], chain))
    return out, vlast, nxt


def privacy_boxes(w: Work, st: dict) -> list[dict]:
    """The blur boxes (screen pixels, with the source spans each is on) the owner's choices call for."""
    from .. import privacy_groups

    flags_path = w / "privacy" / "flags.json"
    if flags_path.exists() and privacy_groups.uses_groups(w):
        flags, regions = privacy_groups.blur_targets(w, st["pending"])
        return blur_boxes(flags, regions, tuple(w.source["screen_size"]))
    if flags_path.exists():
        doc = read_json(flags_path)
        decisions = read_json(w / "privacy" / "decisions.json", {"version": 1, "flags": {}})
        chosen = decide(doc["flags"], decisions, st["pending"])
        return blur_boxes(chosen, st["manual"], tuple(w.source["screen_size"]))
    if not (w.plan.get("privacy") or {}).get("skip"):
        raise SystemExit("render: no privacy scan yet (run privacy-scan, or set plan.privacy.skip)")
    return []


def _run(w: Work) -> None:
    st = _settings(w)
    tl = read_json(w / "cut" / "timeline.json")
    rdir = w / "render"
    rdir.mkdir(parents=True, exist_ok=True)

    boxes = privacy_boxes(w, st)

    reason = no_bubble_reason(w)
    if reason:
        print(f"[studio] render: note: {reason}", file=sys.stderr)
    inputs, graph, n_video = build_graph(w, tl, st, boxes, rdir)
    width, height = st["width"], st["height"]
    audio_idx = n_video
    inputs += ["-i", str(w / "audio" / "program.wav")]
    vlast = "base"
    nxt = n_video + 1  # the next input's index
    x, y, side, radius = bubble_geometry(w.source.get("camera_layout", {}), width, height)
    # The mask is one image looped: give it the video's length, or ffmpeg keeps looping it after
    # everything else has ended and never finishes.
    mask_args = ["-loop", "1", "-framerate", str(FPS), "-t", f"{tl['duration'] + 1:.4f}", "-i"]
    parts = mascot_conf(w.plan).get("parts")
    if st["mascot"]:
        mask = _mask(w, side, radius)
        m_idx, k_idx = nxt, nxt + 1
        nxt += 2
        inputs += ["-i", str(w / "mascot" / "track.mp4")]
        inputs += [*mask_args, str(mask)]
        on = _part_spans(tl, parts)
        graph += (
            f";[{m_idx}:v]fps={FPS},scale={side}:{side},format=yuva420p[mv]"
            f";[{k_idx}:v]format=gray,scale={side}:{side}[mk]"
            f";[mv][mk]alphamerge=shortest=1[mascot]"
            f";[{vlast}][mascot]overlay=x={x}:y={y}:shortest=0:eof_action=pass:enable='{media.between(on)}'[vm]"
        )
        vlast = "vm"
    if st.get("camera"):
        mask = _mask(w, side, radius)
        k_idx = nxt
        nxt += 1
        inputs += [*mask_args, str(mask)]
        # Beside a mascot, the camera takes the parts the mascot doesn't; alone, every part.
        on = _part_spans(tl, parts, others=True) if st["mascot"] else _part_spans(tl, None)
        graph += (
            f";[cam]format=yuva420p[cv]"
            f";[{k_idx}:v]format=gray,scale={side}:{side}[ck]"
            f";[cv][ck]alphamerge=shortest=1[camb]"
            f";[{vlast}][camb]overlay=x={x}:y={y}:shortest=0:eof_action=pass:enable='{media.between(on)}'[vk]"
        )
        vlast = "vk"
    if st.get("overlays"):
        extra, vlast, nxt = overlay_chain(w, tl, st, vlast, nxt, (x, y, side, radius), mask_args, rdir)
        for ov_inputs, chain in extra:
            inputs += ov_inputs
            graph += chain
    if st["burn_captions"]:
        graph += f";[{vlast}]subtitles=filename='{media.esc_filter_path(w / 'captions' / 'program.ass')}'[vc]"
        vlast = "vc"
    graph += (
        f";[{vlast}]"
        + ",".join(x for x in ("format=yuv420p", encoders.h264().upload_filter()) if x)
        + "[vout]"
    )
    loud = read_json(w / "audio" / "loudness.json").get("measured", {})
    if loud.get("input_i") and loud.get("input_i") != "-inf":
        af = (
            "loudnorm=I=-14:TP=-1.5:LRA=11:"
            f"measured_I={loud['input_i']}:measured_TP={loud['input_tp']}:measured_LRA={loud['input_lra']}:"
            f"measured_thresh={loud['input_thresh']}:offset={loud['target_offset']}:linear=true,aresample=48000"
        )
    else:
        af = "anull"
    graph += f";[{audio_idx}:a]{af}[aout]"
    script = rdir / "graph.txt"
    script.write_text(graph)
    out = w / "out" / st["file"]
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_suffix(".part.mp4")
    cmd = media.ff(
        *encoders.h264().global_args(),
        "-filter_complex_threads",
        str(config.FFMPEG_THREADS),
        "-threads",
        str(config.FFMPEG_THREADS),
        *inputs,
        "-/filter_complex",
        str(script),
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-t",
        f"{tl['duration']:.4f}",
        "-r",
        str(FPS),
        *encoders.h264().args(st["bitrate"], maxrate="16M", bufsize="24M", profile="high"),
        "-c:a",
        media.aac_encoder(),
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-movflags",
        "+faststart",
        str(part),
    )
    heavy.run(cmd, w.log("render"))
    part.replace(out)
    write_json(
        rdir / "render.json",
        {
            "output": str(out),
            "duration": tl["duration"],
            "blur_regions": len(boxes),
            "blurs": boxes,
            "mascot": st["mascot"],
            "camera": bool(st.get("camera")),
            "captions_burned": st["burn_captions"],
        },
    )
    from ..decisions import record_render

    record_render(w)


def _inputs(w: Work) -> list[Path]:
    st = _settings(w)
    ins = [
        Path(w.source["screen"]),
        w / "cut" / "timeline.json",
        w / "audio" / "program.wav",
        w / "audio" / "loudness.json",
    ]
    if st["mascot"]:
        ins.append(w / "mascot" / "track.mp4")
    if st.get("camera"):
        ins.append(Path(w.source["camera"]))
    if st["burn_captions"]:
        ins.append(w / "captions" / "program.ass")
    for ov in st.get("overlays") or []:
        if ov.get("video"):
            ins.append(overlay_path(w, ov["video"]))
    return ins


register(
    Step(
        name="render",
        summary="render the finished video in one ffmpeg pass (cut, blurs, mascot, captions, loudness)",
        run=_run,
        inputs=_inputs,
        optional_inputs=lambda w: [w / "privacy" / "flags.json", w / "privacy" / "decisions.json"],
        outputs=lambda w: [w / "out" / _settings(w)["file"]],
        params=_settings,
        heavy=True,
        need_gb=4.0,
    )
)
