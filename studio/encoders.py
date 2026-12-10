"""The H.264 encoder for renders and clips: the GPU's when this machine has one that works, else x264.

Picked once per process from `ffmpeg -encoders`, in this order:

- macOS: h264_videotoolbox (Apple's media engine);
- elsewhere: h264_nvenc (NVIDIA), h264_qsv (Intel Quick Sync), h264_vaapi (Linux VA-API);
- everywhere: libx264 (software).

A hardware encoder is used only if a tiny test encode with it succeeds: ffmpeg lists NVENC in
builds that run on machines without an NVIDIA card. STUDIO_VIDEO_ENCODER forces one
(`videotoolbox`, `nvenc`, `qsv`, `vaapi`, `x264`).

Quality stays equivalent across encoders: the hardware ones get the same average bitrate and
peak as VideoToolbox; x264 runs in constrained-quality mode (CRF 18, capped at the same peak),
which looks at least as good at that bitrate.
"""

from __future__ import annotations

import functools
import os
import subprocess
import sys
from dataclasses import dataclass

from . import config

VAAPI_DEVICE = os.environ.get("STUDIO_VAAPI_DEVICE", "/dev/dri/renderD128")
X264_CRF = "18"


@dataclass(frozen=True)
class Encoder:
    kind: str  # videotoolbox | nvenc | qsv | vaapi | x264
    codec: str  # the ffmpeg encoder name

    @property
    def hardware(self) -> bool:
        return self.kind != "x264"

    def global_args(self) -> list[str]:
        """Options that go before the inputs."""
        return ["-vaapi_device", VAAPI_DEVICE] if self.kind == "vaapi" else []

    def decode_args(self) -> list[str]:
        """Input options for hardware decoding where it's known to help (VideoToolbox only)."""
        return ["-hwaccel", "videotoolbox"] if self.kind == "videotoolbox" else []

    def upload_filter(self) -> str:
        """A filter to append to the last video filter chain ("" when none is needed): VA-API
        encodes from GPU surfaces, so frames are uploaded first."""
        return "format=nv12,hwupload" if self.kind == "vaapi" else ""

    def args(
        self, bitrate: str, maxrate: str | None = None, bufsize: str | None = None, profile: str | None = None
    ) -> list[str]:
        """Output options: codec and rate control for an average `bitrate` (e.g. "10M"), peaking at
        `maxrate` (default 1.5x the average; VideoToolbox keeps its own default unless given)."""
        prof = ["-profile:v", profile] if profile else []
        if self.kind == "videotoolbox":  # exactly what studio always passed it
            cap = ["-maxrate", maxrate, "-bufsize", bufsize or _scale(maxrate, 1.5)] if maxrate else []
            return ["-c:v", self.codec, "-b:v", bitrate, *cap, *prof]
        peak = maxrate or _scale(bitrate, 1.5)
        buf = bufsize or _scale(peak, 1.5)
        cap = ["-maxrate", peak, "-bufsize", buf]
        if self.kind == "x264":
            return [
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                X264_CRF,
                *cap,
                *prof,
                "-pix_fmt",
                "yuv420p",
            ]
        if self.kind == "nvenc":
            return ["-c:v", self.codec, "-preset", "p5", "-rc", "vbr", "-b:v", bitrate, *cap, *prof]
        if self.kind == "qsv":
            return ["-c:v", self.codec, "-preset", "medium", "-b:v", bitrate, *cap, *prof]
        return ["-c:v", self.codec, "-b:v", bitrate, *cap, *prof]  # vaapi


CANDIDATES = {
    "videotoolbox": "h264_videotoolbox",
    "nvenc": "h264_nvenc",
    "qsv": "h264_qsv",
    "vaapi": "h264_vaapi",
    "x264": "libx264",
}
SOFTWARE = Encoder("x264", "libx264")


def _scale(rate: str, factor: float) -> str:
    """'10M' * 1.5 -> '15M' (k, M or plain bits per second)."""
    unit = rate[-1] if rate[-1:] in ("k", "K", "M", "m") else ""
    try:
        value = float(rate[:-1] if unit else rate) * factor
    except ValueError:
        return rate
    return f"{value:g}{unit}"


def listed(encoders_output: str) -> set[str]:
    """Encoder names in `ffmpeg -encoders` output."""
    names = set()
    for line in encoders_output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in "VAS":
            names.add(parts[1])
    return names


def preference(platform: str) -> list[str]:
    """Hardware encoders to try, best first, on this platform."""
    if platform == "darwin":
        return ["videotoolbox"]
    if platform == "win32":
        return ["nvenc", "qsv"]
    return ["nvenc", "qsv", "vaapi"]


def choose(encoders_output: str, platform: str, works=lambda enc: True, forced: str | None = None) -> Encoder:
    """The encoder to use, given `ffmpeg -encoders` output and a test that a hardware encoder
    really works. Pure apart from `works`, so it can be tested with fake ffmpeg output."""
    have = listed(encoders_output)
    if forced:
        kind = forced.lower().removeprefix("h264_").replace("libx264", "x264")
        if kind not in CANDIDATES:
            raise SystemExit(f"STUDIO_VIDEO_ENCODER must be one of {', '.join(CANDIDATES)}, not {forced!r}")
        if CANDIDATES[kind] not in have:
            raise SystemExit(f"STUDIO_VIDEO_ENCODER={forced}: this ffmpeg has no {CANDIDATES[kind]}")
        return Encoder(kind, CANDIDATES[kind])
    for kind in preference(platform):
        enc = Encoder(kind, CANDIDATES[kind])
        if enc.codec in have and works(enc):
            return enc
    if "libx264" in have:
        return SOFTWARE
    raise SystemExit(
        "this ffmpeg has no H.264 encoder (no libx264 and no working hardware encoder). "
        + config.FFMPEG_INSTALL_HINT
    )


def _works(ffmpeg: str, enc: Encoder) -> bool:
    """A 2-frame test encode: is the hardware really there?"""
    vf = ",".join(x for x in ("format=yuv420p", enc.upload_filter()) if x)
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", *enc.global_args(),
           "-f", "lavfi", "-i", "color=c=black:s=256x144:r=30:d=0.1", "-frames:v", "2", "-vf", vf,
           *enc.args("2M"), "-f", "null", "-"]  # fmt: skip
    try:
        return subprocess.run(cmd, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@functools.cache
def _detect(ffmpeg: str, platform: str, forced: str | None) -> Encoder:
    try:
        out = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    return choose(out, platform, works=lambda enc: _works(ffmpeg, enc), forced=forced)


def h264() -> Encoder:
    """This machine's H.264 encoder (detected once per process and ffmpeg)."""
    return _detect(config.tools().ffmpeg, sys.platform, os.environ.get("STUDIO_VIDEO_ENCODER") or None)
