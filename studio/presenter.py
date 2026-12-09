"""Who presents the video from the bubble when a plan leaves it open: the owner's default.

The owner sets it once, in their own config file (config.user_config_file()):

    default_presenter = "camera"   # their own camera (falls back to no bubble without a camera track)
    default_presenter = "mascot"   # with default_mascot = "<name>"
    default_presenter = "none"     # no bubble at all

A plan or a flag always wins: `--mascot`, `--no-mascot`, `STUDIO_MASCOT`, or a `mascot` the plan
names. The default is applied as the plan is read (`Work.plan`), never written into it. Pure
functions only, so the rule is easy to test.
"""

from __future__ import annotations

from collections.abc import Sequence

from .config import UserSettings


def is_open(plan: dict) -> bool:
    """The plan doesn't say who presents: no mascot key, null, or a mascot object with no name."""
    m = plan.get("mascot")
    return m is None or (isinstance(m, dict) and not m.get("name"))


def apply_default(plan: dict, settings: UserSettings) -> tuple[dict, list[str]]:
    """The plan with the owner's default presenter filled in where it is open. Returns (plan, notes)."""
    p = settings.default_presenter
    notes: list[str] = []
    if not p:
        return plan, notes
    if not is_open(plan):
        m = plan.get("mascot")
        if p == "camera" and isinstance(m, dict) and m.get("name"):
            notes.append(
                f"the plan names the mascot {m['name']!r}, but your default presenter is your camera; "
                "kept it, as a mascot the plan names wins"
            )
        return plan, notes
    out = dict(plan)
    cur = plan.get("mascot") if isinstance(plan.get("mascot"), dict) else {}
    if p == "mascot":
        out["mascot"] = {**cur, "name": settings.default_mascot}
        notes.append(f"presenter: your default mascot {settings.default_mascot!r}")
    else:
        out["mascot"] = "none"
        if p == "none" and "camera" not in plan:
            out["camera"] = False
        notes.append("presenter: your default, " + ("your camera" if p == "camera" else "no bubble"))
    return out, notes


def request_line(settings: UserSettings, has_camera: bool, mascots: Sequence[str]) -> str | None:
    """What the plan request tells the editor about the presenter, or None for no preference."""
    p = settings.default_presenter
    mascots_line = ", ".join(f"`{m}`" for m in mascots) or "none"
    if p == "camera":
        if has_camera:
            return (
                "- **Presenter**: the owner's default is their own camera in the bubble. Write "
                '`"mascot": "none"` unless the owner asked you for a mascot (installed: '
                f"{mascots_line})."
            )
        return (
            "- **Presenter**: the owner's default is their own camera, but this recording has no camera "
            'track: write `"mascot": "none"`; the video will have no presenter bubble.'
        )
    if p == "mascot":
        return (
            f"- **Presenter**: the owner's default is the mascot `{settings.default_mascot}`. Use it "
            "(`mascot.name`), and choose the parts it appears on (`mascot.parts`, default all), unless "
            "the owner asked for something else."
        )
    if p == "none":
        return (
            '- **Presenter**: the owner wants no bubble by default: write `"mascot": "none"` and '
            '`"camera": false` unless they asked for one.'
        )
    return None
