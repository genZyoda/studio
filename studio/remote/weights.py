"""LivePortrait's weights for a remote worker, fetched from Python rather than the `hf` command.

`hf download --exclude` takes one pattern per flag; extra words become file names to fetch.
`snapshot_download(ignore_patterns=...)` has no such parsing to get wrong.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ID = "KwaiVGI/LivePortrait"
# As LivePortrait's README skips them: git metadata and the docs.
IGNORE_PATTERNS = ("*.git*", "README.md", "docs/*")


def fetch_liveportrait_weights(dest: Path, download: Callable[..., Any] | None = None) -> None:
    """Download the weights into `dest`. `download` defaults to huggingface_hub's snapshot_download."""
    if download is None:
        from huggingface_hub import snapshot_download

        download = snapshot_download
    download(repo_id=REPO_ID, local_dir=str(dest), ignore_patterns=list(IGNORE_PATTERNS))
