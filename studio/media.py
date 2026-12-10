"""Small ffmpeg/ffprobe helpers shared by the steps."""

from __future__ import annotations

import functools
import json
import os
import subprocess
from pathlib import Path

from . import config


def probe(path: Path) -> dict:
    t = config.tools()
    out = subprocess.run(
        [
            t.ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,sample_rate,channels:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def duration(path: Path) -> float:
    return float(probe(path)["format"]["duration"])


def video_info(path: Path) -> dict:
    for s in probe(path).get("streams", []):
        if s.get("codec_type") == "video":
            num, _, den = s.get("r_frame_rate", "30/1").partition("/")
            return {"width": int(s["width"]), "height": int(s["height"]), "fps": float(num) / float(den or 1)}
    raise SystemExit(f"no video stream in {path}")


def ff(*args: str) -> list[str]:
    """An ffmpeg command line with quiet, non-interactive defaults."""
    return [config.tools().ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", *args]


@functools.cache
def aac_encoder() -> str:
    """Apple's AAC encoder (AudioToolbox) when this ffmpeg has it, else ffmpeg's own. ffmpeg's
    own spins forever on some inputs (seen at 192k on steady tones in ffmpeg 9.1)."""
    try:
        out = subprocess.run(
            [config.tools().ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return "aac"
    return "aac_at" if " aac_at " in out else "aac"


def esc_filter_path(p: Path | str) -> str:
    """Escape a path for use inside an ffmpeg filter argument."""
    s = str(p)
    for ch in ("\\", ":", "'", ",", "[", "]", ";"):
        s = s.replace(ch, "\\" + ch)
    return s


def any_of(terms: list[str]) -> str:
    """terms joined with '+' as a balanced tree: ffmpeg's expression parser refuses nesting past
    about 100 levels, and a flat a+b+c+... nests one level per term (a video with 118 kept
    ranges failed to render)."""
    if not terms:
        return "0"
    if len(terms) == 1:
        return terms[0]
    mid = len(terms) // 2
    return f"({any_of(terms[:mid])}+{any_of(terms[mid:])})"


def between(ranges: list[tuple[float, float]], var: str = "t") -> str:
    """An ffmpeg expression true inside any [a, b) range."""
    return any_of([f"between({var},{a - 0.0005:.4f},{b - 0.0005:.4f})" for a, b in ranges])


FONTS = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",  # macOS
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # Debian, Ubuntu
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",  # Fedora
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",  # Arch
)


def font() -> str:
    """A bold font file for drawtext: STUDIO_FONT, else a common one for this OS ("" if none)."""
    env = os.environ.get("STUDIO_FONT")
    windir = os.environ.get("WINDIR", r"C:\Windows")
    for p in (env, *FONTS, str(Path(windir) / "Fonts" / "arialbd.ttf")):
        if p and Path(p).exists():
            return p
    return ""


PRE_ROLL = 2.0  # seconds decoded before a cut so a screen recording's last frame before it is known


def seek_args(a: float, b: float | None = None) -> list[str]:
    """Input options to read source seconds [a, b) with some pre-roll (pair with cfr_chain)."""
    start = max(0.0, a - PRE_ROLL)
    # -noaccurate_seek: decode from the keyframe before `start`, so the frame still on screen at
    # `start` is known. An accurate seek drops it, and fps would then fill the gap with a LATER
    # frame: content shown before it appeared (and before its blur starts).
    # No input -t: with -noaccurate_seek it counts from the keyframe, not from `start`, and can
    # cut the part short. cfr_chain's trim=end_frame ends the stream instead.
    return ["-noaccurate_seek", "-ss", f"{start:.4f}"]


def cfr_chain(a: float, b: float, fps: int) -> str:
    """Exactly round((b-a)*fps) frames of source seconds [a, b), at a constant frame rate.

    Screen recordings have a variable frame rate (a frame only when something changes), so after
    a seek the first decoded frame can come well after `a`. Decoding from a little earlier and
    letting `fps` repeat frames on a fixed grid keeps every part its exact length; tpad + trim
    make the count exact even when the source ends early.
    """
    start = max(0.0, a - PRE_ROLL)
    n = round((b - a) * fps)
    return (
        f"setpts=PTS+{start:.6f}/TB,fps={fps}:start_time={start:.6f},"
        f"trim=start={a - 0.25 / fps:.6f},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop=-1,trim=end_frame={n}"
    )
