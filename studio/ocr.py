"""Reading text off a screen frame: macOS Vision (through ocrmac) when it's there, else Tesseract.

recognize() returns Vision's shape on every platform: [(text, confidence 0-1, [x, y, w, h])], one
entry per line of text, the box in fractions of the image with its origin at the bottom left.

- macOS: Vision through ocrmac (the `privacy` extra). Built into the OS, no model download.
- Linux and Windows (or macOS without ocrmac): the `tesseract` command (STUDIO_TESSERACT names
  it), read as TSV and grouped into lines. No Python package needed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

INSTALL_HINT = (
    "the privacy scan needs OCR: on macOS `pip install -e '.[privacy]'` (Apple Vision); "
    "on Linux `sudo apt install tesseract-ocr` (or `sudo dnf install tesseract`); "
    "on Windows `winget install UB-Mannheim.TesseractOCR` (or `choco install tesseract`); "
    "or set STUDIO_TESSERACT to the tesseract binary"
)


class OCRUnavailable(ImportError):
    """No OCR engine on this machine (an ImportError, so callers that treat a missing ocrmac as
    "no OCR" keep working)."""


def tesseract() -> str | None:
    env = os.environ.get("STUDIO_TESSERACT")
    if env:
        return env if Path(env).exists() else shutil.which(env)
    found = shutil.which("tesseract")
    if found:
        return found
    for p in (r"C:\Program Files\Tesseract-OCR\tesseract.exe", "/opt/homebrew/bin/tesseract"):
        if Path(p).exists():
            return p
    return None


def _has_ocrmac() -> bool:
    import importlib.util

    return importlib.util.find_spec("ocrmac") is not None


def backend() -> str | None:
    """ "vision", "tesseract" or None. STUDIO_OCR=tesseract skips Vision."""
    if os.environ.get("STUDIO_OCR") != "tesseract" and _has_ocrmac():
        return "vision"
    return "tesseract" if tesseract() else None


def available() -> bool:
    return backend() is not None


def recognize(path: Path, level: str = "accurate") -> list[tuple[str, float, list[float]]]:
    which = backend()
    if which == "vision":
        return _vision(path, level)
    if which == "tesseract":
        return _tesseract(path)
    raise OCRUnavailable(INSTALL_HINT)


def _vision(path: Path, level: str) -> list[tuple[str, float, list[float]]]:
    from ocrmac import ocrmac  # macOS only

    try:
        import objc

        with objc.autorelease_pool():
            return ocrmac.OCR(str(path), recognition_level=level, language_preference=["en-US"]).recognize()
    except ImportError:
        return ocrmac.OCR(str(path), recognition_level=level).recognize()


def _tesseract(path: Path) -> list[tuple[str, float, list[float]]]:
    exe = tesseract()
    if not exe:
        raise OCRUnavailable(INSTALL_HINT)
    out = subprocess.run(
        [exe, str(path), "stdout", "--psm", "11", "tsv"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if out.returncode != 0:
        raise SystemExit(f"tesseract failed on {path.name}: {out.stderr.strip()[:300]}")
    return parse_tsv(out.stdout)


def parse_tsv(tsv: str) -> list[tuple[str, float, list[float]]]:
    """Tesseract's TSV (words, top-left pixel boxes) -> Vision-shaped lines."""
    rows = [r.split("\t") for r in tsv.splitlines()]
    if not rows or rows[0][:1] != ["level"]:
        return []
    head = rows[0]
    col = {k: i for i, k in enumerate(head)}
    width = height = 0
    lines: dict[tuple[str, str, str, str], list[list[str]]] = {}
    for r in rows[1:]:
        if len(r) < len(head):
            continue
        if r[col["level"]] == "1":  # the page: the image size
            width, height = int(r[col["width"]]), int(r[col["height"]])
            continue
        if r[col["level"]] != "5" or not r[col["text"]].strip():
            continue
        key = (r[col["page_num"]], r[col["block_num"]], r[col["par_num"]], r[col["line_num"]])
        lines.setdefault(key, []).append(r)
    if not width or not height:
        return []
    found = []
    for words in lines.values():
        left = min(int(w[col["left"]]) for w in words)
        top = min(int(w[col["top"]]) for w in words)
        right = max(int(w[col["left"]]) + int(w[col["width"]]) for w in words)
        bottom = max(int(w[col["top"]]) + int(w[col["height"]]) for w in words)
        confs = [float(w[col["conf"]]) for w in words if float(w[col["conf"]]) >= 0]
        text = " ".join(w[col["text"]].strip() for w in words)
        box = [left / width, 1 - bottom / height, (right - left) / width, (bottom - top) / height]
        found.append((text, (sum(confs) / len(confs) / 100) if confs else 0.0, box))
    return found
