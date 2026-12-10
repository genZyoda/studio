"""cap: Cap's own transcript, summary and chapters for a shared recording (see studio/cap.py).

Light and quick (two small downloads per take). A recording that was never shared, or a failed
download, is written down as such and never stops the make; `studio step <work> cap --force`
tries again."""

from __future__ import annotations

import sys

from .. import cap
from ..workdir import Work
from . import Step, register


def _run(w: Work) -> None:
    doc = cap.fetch(w)
    for t in doc["takes"]:
        what = (
            f"{t['cues']} transcript lines, {len(t.get('chapters', []))} chapters"
            if t["shared"]
            else t["reason"]
        )
        print(f"[studio] cap: {t['take']}: {what}", file=sys.stderr, flush=True)


register(
    Step(
        name="cap",
        summary="fetch Cap's own transcript, summary and chapters for a shared recording",
        run=_run,
        inputs=cap.meta_files,
        optional_inputs=cap.offsets_file,  # an edited offset moves every time
        outputs=lambda w: [w / "cap" / "cap.json"],
        params=lambda w: {
            "v": cap.VERSION,
            "takes": [[cap.share_link(t["dir"]), t["offset"], t["duration"]] for t in cap.takes(w)],
        },
        heavy=False,
        need_gb=0.0,
        enabled=lambda w: bool(cap.takes(w)),
    )
)
