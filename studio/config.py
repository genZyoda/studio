"""Where studio finds its tools and folders.

Every path can be overridden with an environment variable, so the same steps run on another
machine (or a cloud runner) without code changes. Nothing here is personal: defaults are
generic locations under the user's home folder.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import sys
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
