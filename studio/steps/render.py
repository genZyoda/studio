"""render: the finished video in ONE ffmpeg pass, encoded on the GPU (VideoToolbox).

The graph, per part of the program:
  screen (seeked to the part) -> 30 fps on the source clock -> privacy blurs, each switched on
  only between its times (delogo, so the hidden pixels are replaced, not just softened)
  -> keep only the cut's seconds -> fit 1920x1080
then cards and parts are concatenated, the mascot track (or, with no mascot, the speaker's own
camera, cut the same way) is laid over the camera spot through a rounded mask, captions are burned in if the plan asks, and the program audio is
loudness-normalised (two-pass numbers from the audio step) and muxed.
"""

from __future__ import annotations

from pathlib import Path

from .. import config, heavy, media
from ..privacy import blur_boxes, decide
from ..timeline import normalize
from ..workdir import Work, read_json, write_json
from . import Step, register
from .mascot import mascot_conf, mascot_enabled

W, H, FPS = 1920, 1080, 30


def bubble(w: Work) -> str | None:
    """What sits in the camera bubble: the mascot, else the speaker's own camera (`mascot: "none"`
    or no mascot named), unless the recording has no camera, Cap hid it, or `plan.camera` is false."""
    if mascot_enabled(w):
        return "mascot"
    cam = w.source.get("camera")
    if (
        cam
        and Path(cam).exists()
        and w.source.get("camera_size")
        and not (w.source.get("camera_layout") or {}).get("hidden")
        and w.plan.get("camera", True) is not False
    ):
        return "camera"
    return None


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
    if shown == "camera":  # only when on, so folders rendered before the camera bubble stay done
        st["camera"] = True
    return st


def bubble_geometry(layout: dict, width: int, height: int) -> tuple[int, int, int, int]:
    """(x, y, side, radius) of the camera bubble, matching Cap's layout settings."""
    side = int(round(height * float(layout.get("size", 30.0)) / 88 / 2) * 2)
    margin = int(round(height * 0.045))
    x = {"left": margin, "center": (width - side) // 2}.get(layout.get("x", "right"), width - side - margin)
    y = {"top": margin, "center": (height - side) // 2}.get(layout.get("y", "bottom"), height - side - margin)
    radius = int(side * 0.5 * min(float(layout.get("rounding", 100.0)), 100.0) / 100 * 0.45)
    return x, y, side, max(radius, 1)


def _delogo_chain(boxes: list[dict], t0: float, t1: float) -> list[str]:
    chain = []
    for b in boxes:
        spans = [(a, c) for a, c in b["spans"] if c > t0 and a < t1]
        if not spans:
            continue
        chain.append(
            f"delogo=x={b['x']}:y={b['y']}:w={b['w']}:h={b['h']}:show=0:enable='{media.between(spans)}'"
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
        cw, ch = src["camera_size"]
        crop = min(int(cw), int(ch))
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
                    f"color=c=black:s={cam_side}x{cam_side}:r={FPS}:d={dur:.4f},format=yuv420p,setsar=1[c{n}]"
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
            "-hwaccel",
            "videotoolbox",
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
            # same select, then a centred square scaled to the bubble.
            inputs += ["-hwaccel", "videotoolbox", *media.seek_args(s0, s1), "-i", src["camera"]]
            idx += 1
            cam = [
                f"[{idx}:v]setpts=PTS+{start:.6f}/TB",
                f"trim=end={s1 + 1:.4f}",
                f"fps={FPS}:start_time={start:.6f}",
                f"select='{sel}'",
                f"setpts=N/({FPS}*TB)",
                "tpad=stop_mode=clone:stop=-1",
                f"trim=end_frame={n_frames}",
                f"crop={crop}:{crop}",
                f"scale={cam_side}:{cam_side}:flags=lanczos",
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


def _mascot_on(tl: dict, w: Work) -> list[tuple[float, float]]:
    """Program spans of the source parts the bubble shows over (plan.mascot.parts, default all)."""
    parts = mascot_conf(w.plan).get("parts")
    spans = []
    for item in tl["items"]:
        if item["type"] != "source" or (parts and item["name"] not in parts):
            continue
        for s in item["segments"]:
            spans.append((s["prog_start"], s["prog_start"] + s["src_end"] - s["src_start"]))
    return normalize(spans)


def _mask(w: Work, side: int, radius: int) -> Path:
    p = w / "render" / f"mask-{side}-{radius}.png"
    if p.exists():
        return p
    s2, r2 = side * 2, radius * 2
    expr = f"255*lte(pow(max(abs(X-W/2)-(W/2-{r2}),0),2)+pow(max(abs(Y-H/2)-(H/2-{r2}),0),2),{r2 * r2})"
    heavy.run(
        media.ff(
            "-f",
            "lavfi",
            "-i",
            f"color=c=white:s={s2}x{s2}:d=1",
            "-frames:v",
            "1",
            "-vf",
            f"format=gray,geq=lum='{expr}',scale={side}:{side}:flags=area",
            str(p),
        ),
        w.log("render"),
    )
    return p


def _run(w: Work) -> None:
    st = _settings(w)
    tl = read_json(w / "cut" / "timeline.json")
    rdir = w / "render"
    rdir.mkdir(parents=True, exist_ok=True)

    flags_path = w / "privacy" / "flags.json"
    boxes: list[dict] = []
    if flags_path.exists():
        doc = read_json(flags_path)
        decisions = read_json(w / "privacy" / "decisions.json", {"version": 1, "flags": {}})
        chosen = decide(doc["flags"], decisions, st["pending"])
        boxes = blur_boxes(chosen, st["manual"], tuple(w.source["screen_size"]))
    elif not (w.plan.get("privacy") or {}).get("skip"):
        raise SystemExit("render: no privacy scan yet (run privacy-scan, or set plan.privacy.skip)")

    inputs, graph, n_video = build_graph(w, tl, st, boxes, rdir)
    width, height = st["width"], st["height"]
    audio_idx = n_video
    inputs += ["-i", str(w / "audio" / "program.wav")]
    vlast = "base"
    if st["mascot"]:
        x, y, side, radius = bubble_geometry(w.source.get("camera_layout", {}), width, height)
        mask = _mask(w, side, radius)
        m_idx, k_idx = n_video + 1, n_video + 2
        # The mask is one image looped: give it the video's length, or ffmpeg keeps looping it
        # after everything else has ended and never finishes.
        mask_len = f"{tl['duration'] + 1:.4f}"
        inputs += ["-i", str(w / "mascot" / "track.mp4")]
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", mask_len, "-i", str(mask)]
        on = _mascot_on(tl, w)
        graph += (
            f";[{m_idx}:v]fps={FPS},scale={side}:{side},format=yuva420p[mv]"
            f";[{k_idx}:v]format=gray,scale={side}:{side}[mk]"
            f";[mv][mk]alphamerge=shortest=1[mascot]"
            f";[base][mascot]overlay=x={x}:y={y}:shortest=0:eof_action=pass:enable='{media.between(on)}'[vm]"
        )
        vlast = "vm"
    elif st.get("camera"):
        x, y, side, radius = bubble_geometry(w.source.get("camera_layout", {}), width, height)
        mask = _mask(w, side, radius)
        k_idx = n_video + 1
        mask_len = f"{tl['duration'] + 1:.4f}"
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", mask_len, "-i", str(mask)]
        on = _mascot_on(tl, w)
        graph += (
            f";[cam]format=yuva420p[cv]"
            f";[{k_idx}:v]format=gray,scale={side}:{side}[ck]"
            f";[cv][ck]alphamerge=shortest=1[camb]"
            f";[base][camb]overlay=x={x}:y={y}:shortest=0:eof_action=pass:enable='{media.between(on)}'[vm]"
        )
        vlast = "vm"
    if st["burn_captions"]:
        graph += f";[{vlast}]subtitles=filename='{media.esc_filter_path(w / 'captions' / 'program.ass')}'[vc]"
        vlast = "vc"
    graph += f";[{vlast}]format=yuv420p[vout]"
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
        "-c:v",
        "h264_videotoolbox",
        "-b:v",
        st["bitrate"],
        "-maxrate",
        "16M",
        "-bufsize",
        "24M",
        "-profile:v",
        "high",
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
