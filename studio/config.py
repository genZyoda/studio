"""Where studio finds its tools and folders.

Every path can be overridden with an environment variable, so the same steps run on another
machine (or a cloud runner) without code changes. Nothing here is personal: defaults are
generic locations under the user's home folder.
"""

from __future__ import annotations

import math
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home()


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def _first_existing(*candidates: str | Path | None) -> str | None:
    for c in candidates:
        if not c:
            continue
        p = Path(c).expanduser()
        if p.exists():
            return str(p)
        found = shutil.which(str(c))
        if found:
            return found
    return None


@dataclass(frozen=True)
class Tools:
    ffmpeg: str
    ffprobe: str
    auto_editor: str | None
    whisper_python: str | None
    liveportrait_dir: Path | None
    liveportrait_python: str | None
    rhubarb: str | None


def tools() -> Tools:
    ffmpeg = _first_existing(
        os.environ.get("STUDIO_FFMPEG"), "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "ffmpeg"
    )
    if not ffmpeg:
        raise SystemExit("studio needs ffmpeg (with libass and drawtext): set STUDIO_FFMPEG")
    ffprobe = _first_existing(
        os.environ.get("STUDIO_FFPROBE"), str(Path(ffmpeg).with_name("ffprobe")), "ffprobe"
    )
    lp_dir = _env_path("STUDIO_LIVEPORTRAIT_DIR", HOME / "tools" / "LivePortrait")
    return Tools(
        ffmpeg=ffmpeg,
        ffprobe=ffprobe or "ffprobe",
        auto_editor=_first_existing(os.environ.get("STUDIO_AUTO_EDITOR"), "auto-editor"),
        whisper_python=_first_existing(
            os.environ.get("STUDIO_WHISPER_PYTHON"), HOME / "tools" / "video-venv" / "bin" / "python"
        ),
        liveportrait_dir=lp_dir if lp_dir.exists() else None,
        liveportrait_python=_first_existing(
            os.environ.get("STUDIO_LIVEPORTRAIT_PYTHON"), lp_dir / ".venv" / "bin" / "python"
        ),
        rhubarb=_first_existing(
            os.environ.get("STUDIO_RHUBARB"), HOME / "tools" / "rhubarb" / "rhubarb", "rhubarb"
        ),
    )


def studio_root() -> Path:
    """Folder that holds one work folder per recording, plus the shared lock."""
    return _env_path("STUDIO_ROOT", HOME / "Movies" / "studio")


def lock_path() -> Path:
    """The one machine-wide heavy-step lock, shared by every studio root on this machine."""
    env = os.environ.get("STUDIO_LOCK")
    return Path(env).expanduser() if env else Path.home() / "Movies" / "studio" / ".heavy.lock"


def mascots_dir() -> Path:
    return _env_path("STUDIO_MASCOTS", studio_root() / "mascots")


def private_terms_file() -> Path:
    """Optional, local-only list of extra words to flag in the privacy scan (one regex per line)."""
    return _env_path("STUDIO_PRIVATE_TERMS", HOME / ".config" / "studio" / "private-terms.txt")


def user_config_file() -> Path:
    """The owner's own settings for every recording, kept on their machine (never in a work folder)."""
    return _env_path("STUDIO_CONFIG", HOME / ".config" / "studio" / "config.toml")


# Who sits in the bubble when a plan doesn't say: the speaker's own camera, a mascot, or nobody.
PRESENTERS = ("camera", "mascot", "none")


@dataclass(frozen=True)
class UserSettings:
    default_presenter: str | None = None  # None: no preference (a plan or flag decides)
    default_mascot: str | None = None  # the mascot `default_presenter = "mascot"` uses


def user_settings() -> UserSettings:
    """Read the owner's config file (TOML). A missing file means no preferences; a broken one stops
    with the reason, so a typo never silently changes who appears in a video."""
    import tomllib

    path = user_config_file()
    try:
        doc = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return UserSettings()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SystemExit(f"{path}: can't read the studio config ({e})") from None
    presenter = doc.get("default_presenter")
    if presenter is not None and presenter not in PRESENTERS:
        raise SystemExit(
            f"{path}: default_presenter must be one of {', '.join(PRESENTERS)}, not {presenter!r}"
        )
    mascot = doc.get("default_mascot")
    if mascot is not None and (not isinstance(mascot, str) or not mascot.strip()):
        raise SystemExit(f"{path}: default_mascot must be a mascot's folder name")
    if presenter == "mascot" and not mascot:
        raise SystemExit(f'{path}: default_presenter = "mascot" needs default_mascot = "<name>"')
    return UserSettings(default_presenter=presenter, default_mascot=mascot)


# Memory kept free for the owner's own apps, in GB. A heavy step waits until it can start
# without eating into this.
RESERVE_GB = float(os.environ.get("STUDIO_RESERVE_GB", "8"))


# PyTorch on Apple silicon: cap how much unified memory MPS may take (fraction of the
# recommended maximum working set). LivePortrait needs far less than this.
def _ratio(env: str, default: str) -> str:
    try:
        v = float(os.environ.get(env, default))
        if not math.isfinite(v):
            return default
        return str(min(max(v, 0.05), 1.0))
    except ValueError:
        return default


MPS_WATERMARK = _ratio("STUDIO_MPS_WATERMARK", "0.35")
# PyTorch refuses a high watermark below its low one (default 1.4), so set both.
MPS_LOW_WATERMARK = str(min(float(MPS_WATERMARK) * 0.8, 1.0))

# Threads ffmpeg may use for filters and decoding in a render. Bounded so a render can't
# swamp the machine.
FFMPEG_THREADS = int(os.environ.get("STUDIO_FFMPEG_THREADS", "6"))
