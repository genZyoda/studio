"""Where studio finds its tools and folders.

Every path can be overridden with an environment variable, so the same steps run on another
machine (or a cloud runner) without code changes. Nothing here is personal: defaults are
generic locations under the user's home folder, chosen per OS in platforms.py.
"""

from __future__ import annotations

import functools
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import platforms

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


# Homebrew's ffmpeg-full (libass, drawtext, VideoToolbox): a fallback on macOS when the ffmpeg on
# PATH is missing, since Homebrew doesn't link ffmpeg-full into PATH.
HOMEBREW_FFMPEG = "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"


def tools_dir() -> Path:
    """Where the heavy tools' own environments live by default (STUDIO_TOOLS_DIR, else ~/tools)."""
    return _env_path("STUDIO_TOOLS_DIR", HOME / "tools")


def _whisper_python() -> str | None:
    """STUDIO_WHISPER_PYTHON, else <tools>/video-venv, else this Python when it has a Whisper
    backend installed (`pip install -e '.[whisper]'`)."""
    found = _first_existing(
        os.environ.get("STUDIO_WHISPER_PYTHON"), platforms.venv_python(tools_dir() / "video-venv")
    )
    if found:
        return found
    import importlib.util

    if any(importlib.util.find_spec(m) for m in ("mlx_whisper", "faster_whisper")):
        return sys.executable
    return None


# Filters studio's renders can't do without: burned-in captions (libass) and text on thumbnails
# and cards (freetype).
REQUIRED_FILTERS = ("subtitles", "drawtext")


@functools.cache
def ffmpeg_filters(ffmpeg: str) -> frozenset[str]:
    """The filters an ffmpeg build has (empty if it can't be run)."""
    try:
        out = subprocess.run(
            [ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    names = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "->" in parts[2]:
            names.add(parts[1])
    return frozenset(names)


def missing_filters(ffmpeg: str) -> list[str]:
    have = ffmpeg_filters(ffmpeg)
    return [f for f in REQUIRED_FILTERS if f not in have]


@functools.cache
def _pick_ffmpeg(env: str | None, on_path: str | None) -> str | None:
    """STUDIO_FFMPEG as given; else the ffmpeg on PATH, unless it lacks a required filter and
    Homebrew's ffmpeg-full (macOS) has them all."""
    if env:
        return _first_existing(env)
    candidates = [c for c in (on_path, HOMEBREW_FFMPEG if platforms.is_macos() else None) if c]
    existing = [c for c in candidates if Path(c).exists()]
    for c in existing:
        if not missing_filters(c):
            return c
    return existing[0] if existing else None


@functools.cache
def ffmpeg_major(ffmpeg: str) -> int | None:
    """ffmpeg's major version (None for a git build like "N-118000-g..." or if it can't be run)."""
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"ffmpeg version n?(\d+)\.", out.stdout)
    return int(m.group(1)) if m else None


def check_ffmpeg(ffmpeg: str | None = None) -> None:
    """Stop with how to install a full ffmpeg when this one is older than 7 (renders read their
    filter graph from a file with `-/filter_complex`) or lacks libass or drawtext."""
    ffmpeg = ffmpeg or tools().ffmpeg
    major = ffmpeg_major(ffmpeg)
    if major is not None and major < 7:
        raise SystemExit(
            f"{ffmpeg} is ffmpeg {major}; studio needs ffmpeg 7 or newer. " + FFMPEG_INSTALL_HINT
        )
    if not ffmpeg_filters(ffmpeg):
        return  # couldn't ask it: the first real command will say what's wrong
    missing = missing_filters(ffmpeg)
    if missing:
        raise SystemExit(
            f"{ffmpeg} lacks the ffmpeg filter(s) {', '.join(missing)} "
            "(built without libass / freetype). " + FFMPEG_INSTALL_HINT
        )


def tools() -> Tools:
    ffmpeg = _pick_ffmpeg(os.environ.get("STUDIO_FFMPEG"), shutil.which("ffmpeg"))
    if not ffmpeg:
        raise SystemExit("studio needs ffmpeg (with libass and drawtext). " + FFMPEG_INSTALL_HINT)
    ffprobe = _first_existing(
        os.environ.get("STUDIO_FFPROBE"),
        str(Path(ffmpeg).with_name(platforms.exe("ffprobe"))),
        "ffprobe",
    )
    lp_dir = _env_path("STUDIO_LIVEPORTRAIT_DIR", tools_dir() / "LivePortrait")
    return Tools(
        ffmpeg=ffmpeg,
        ffprobe=ffprobe or "ffprobe",
        auto_editor=_first_existing(os.environ.get("STUDIO_AUTO_EDITOR"), "auto-editor"),
        whisper_python=_whisper_python(),
        liveportrait_dir=lp_dir if lp_dir.exists() else None,
        liveportrait_python=_first_existing(
            os.environ.get("STUDIO_LIVEPORTRAIT_PYTHON"), platforms.venv_python(lp_dir / ".venv")
        ),
        rhubarb=_first_existing(
            os.environ.get("STUDIO_RHUBARB"),
            tools_dir() / "rhubarb" / platforms.exe("rhubarb"),
            "rhubarb",
        ),
    )


FFMPEG_INSTALL_HINT = (
    "Install a full build (macOS: `brew install ffmpeg-full`; "
    "Debian/Ubuntu: `sudo apt install ffmpeg`; Fedora: `sudo dnf install ffmpeg` from RPM Fusion; "
    "Windows: `winget install Gyan.FFmpeg` or `choco install ffmpeg-full`), "
    "or point STUDIO_FFMPEG at one."
)


def studio_root() -> Path:
    """Folder that holds one work folder per recording, plus the shared lock: STUDIO_ROOT, else
    <Videos>/studio (~/Movies/studio on macOS, ~/Videos/studio on Linux and Windows)."""
    return _env_path("STUDIO_ROOT", platforms.default_studio_root(HOME))


def lock_path() -> Path:
    """The one machine-wide heavy-step lock, shared by every studio root on this machine."""
    env = os.environ.get("STUDIO_LOCK")
    return Path(env).expanduser() if env else platforms.default_studio_root() / ".heavy.lock"


def mascots_dir() -> Path:
    return _env_path("STUDIO_MASCOTS", studio_root() / "mascots")


def private_terms_file() -> Path:
    """Optional, local-only list of extra words to flag in the privacy scan (one regex per line)."""
    return _env_path("STUDIO_PRIVATE_TERMS", platforms.config_dir(HOME) / "private-terms.txt")


def user_config_file() -> Path:
    """The owner's own settings for every recording, kept on their machine (never in a work folder)."""
    return _env_path("STUDIO_CONFIG", platforms.config_dir(HOME) / "config.toml")


# Who sits in the bubble when a plan doesn't say: the speaker's own camera, a mascot, or nobody.
PRESENTERS = ("camera", "mascot", "none")
# What the privacy scan's findings do by default: "blur" them (red ones at once, amber ones until
# the owner leaves them), or only "flag" them, so nothing is blurred until the owner says "blur".
PRIVACY_MODES = ("blur", "flag")


@dataclass(frozen=True)
class UserSettings:
    default_presenter: str | None = None  # None: no preference (a plan or flag decides)
    default_mascot: str | None = None  # the mascot `default_presenter = "mascot"` uses
    privacy_mode: str | None = None  # None: "blur" (or what the plan says)
    review_port: int | None = None  # the review page's fixed port (None: any free port)
    review_on_comment: tuple[str, ...] | None = None  # a command run when new comments are saved
    review_idle_hours: float | None = None  # hours a review server waits with no page open (0: forever)
    taste_db: str | None = None  # the D1 database (its name) that keeps the owner's taste dataset
    taste_wrangler: str | None = None  # the wrangler binary, when it isn't on PATH
    taste_account: str | None = None  # the Cloudflare account id, when the sign-in has more than one
    history_keep: int | None = None  # versions of each video kept in history/ (None: 5)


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
    mode = doc.get("privacy_mode")
    if mode is not None and mode not in PRIVACY_MODES:
        raise SystemExit(f"{path}: privacy_mode must be one of {', '.join(PRIVACY_MODES)}, not {mode!r}")
    port = doc.get("review_port")
    if port is not None and (
        not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535
    ):
        raise SystemExit(f"{path}: review_port must be a port number from 1024 to 65535")
    hook = doc.get("review_on_comment")
    if hook is not None:
        if isinstance(hook, str):
            hook = [hook]
        if not (isinstance(hook, list) and hook and all(isinstance(x, str) and x for x in hook)):
            raise SystemExit(f"{path}: review_on_comment must be a command: a list of strings")
        hook = tuple(hook)
    idle = doc.get("review_idle_hours")
    if idle is not None and (
        not isinstance(idle, (int, float)) or isinstance(idle, bool) or not 0 <= idle <= 24 * 365
    ):
        raise SystemExit(f"{path}: review_idle_hours must be a number of hours (0 keeps it running)")
    tdb = doc.get("taste_db")
    if tdb is not None and not (isinstance(tdb, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", tdb)):
        raise SystemExit(f"{path}: taste_db must be a D1 database name (lowercase letters, digits, dashes)")
    twr = doc.get("taste_wrangler")
    if twr is not None and not (isinstance(twr, str) and twr.strip()):
        raise SystemExit(f"{path}: taste_wrangler must be the path to wrangler")
    tac = doc.get("taste_account")
    if tac is not None and not (isinstance(tac, str) and re.fullmatch(r"[0-9a-f]{32}", tac)):
        raise SystemExit(f"{path}: taste_account must be a Cloudflare account id (32 hex characters)")
    keep = doc.get("history_keep")
    if keep is not None and (not isinstance(keep, int) or isinstance(keep, bool) or not 1 <= keep <= 1000):
        raise SystemExit(f"{path}: history_keep must be a number of versions from 1 to 1000")
    return UserSettings(
        history_keep=keep,
        taste_db=tdb,
        taste_wrangler=twr,
        taste_account=tac,
        review_idle_hours=float(idle) if idle is not None else None,
        default_presenter=presenter,
        default_mascot=mascot,
        privacy_mode=mode,
        review_port=port,
        review_on_comment=hook,
    )


def user_settings_quiet() -> UserSettings:
    """user_settings, but a broken config reads as no preferences (for things that must never fail,
    like the review server and a finished make), with a note."""
    try:
        return user_settings()
    except SystemExit as e:
        print(f"[studio] {e}", file=sys.stderr)
        return UserSettings()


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
