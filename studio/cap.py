"""Cap's own AI output for a shared recording: its transcript, summary and chapters.

When a Cap recording has been shared (recording-meta.json has `sharing.link`), Cap has already
transcribed it and written a title, a summary and chapters. studio reuses them for everything that
isn't a cut: the first draft of chapters and the description, clip candidates, and what a writer
reads. Word-level Whisper stays the source of truth for the cut itself.

Where the takes come from:
- a single Cap recording: the work folder's `source.json` `origin`;
- several takes joined into one source: an `offsets.json` beside the source screen file, a list of
  {"take": <Cap folder name or path>, "offset": seconds, "duration": seconds}. A bare folder name is
  looked up in Cap's recordings folder.

A recording that was never shared, or a network failure, falls back cleanly: the take is listed
with `shared: false` and the reason, and nothing else changes.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import platforms
from .workdir import Work, read_json, write_json

CAP_RECORDINGS = platforms.cap_recordings_dir()  # macOS and Windows (Cap has no Linux app)
SHARE = re.compile(r"^https://cap\.so/s/([A-Za-z0-9_-]{6,64})/?$")
ID = r"[A-Za-z0-9_-]{6,64}"
MEDIA = re.compile(rf"v\.cap\.so/({ID})/({ID})/")
UA = "Mozilla/5.0 (Macintosh) studio"
TIMEOUT = 20
VERSION = 2  # 2: WebVTT times without hours or with short fractions


def takes(w: Work) -> list[dict]:
    """[{take, dir, offset, duration}] for each Cap recording behind this work folder."""
    src = w.source
    if src.get("origin"):
        d = Path(src["origin"])
        return [{"take": d.name, "dir": d, "offset": 0.0, "duration": float(src.get("duration") or 0)}]
    screen = src.get("screen")
    doc = Path(screen).parent / "offsets.json" if screen else None
    if not doc or not doc.exists():
        return []
    try:
        rows = json.loads(doc.read_text())
    except ValueError:
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("take"), str):
            continue
        p = Path(r["take"]).expanduser()
        d = p if p.is_absolute() else CAP_RECORDINGS / p
        try:
            out.append(
                {
                    "take": d.name,
                    "dir": d,
                    "offset": float(r.get("offset", 0)),
                    "duration": float(r["duration"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def meta_files(w: Work) -> list[Path]:
    return [t["dir"] / "recording-meta.json" for t in takes(w) if (t["dir"] / "recording-meta.json").exists()]


def share_link(cap_dir: Path) -> str | None:
    """The take's Cap share link, or None (never shared, or a meta file Cap is still writing)."""
    try:
        meta = read_json(cap_dir / "recording-meta.json", {})
    except (OSError, ValueError):
        return None
    sharing = meta.get("sharing") if isinstance(meta, dict) else None
    link = sharing.get("link") if isinstance(sharing, dict) else None
    link = link.strip() if isinstance(link, str) else ""
    return link if SHARE.match(link) else None


HOSTS = ("cap.so", "v.cap.so")


class _CapOnly(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to https on Cap's own hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != "https" or u.hostname not in HOSTS:
            raise urllib.error.URLError("a redirect away from Cap")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_CapOnly)


def _get(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or u.hostname not in HOSTS:
        raise urllib.error.URLError("not a Cap address")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with _OPENER.open(req, timeout=TIMEOUT) as r:
        return r.read(8_000_000).decode("utf-8", "replace")


def _flight(html: str) -> str:
    """The Next.js data the share page carries (the RSC rows joined)."""
    parts = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html)
    out = []
    for p in parts:
        try:
            out.append(json.loads(f'"{p}"'))
        except ValueError:
            continue
    return "".join(out)


def _text_rows(flight: str) -> dict[str, str]:
    """The flight's text rows (`<id>:T<hex byte length>,<text>`), read in order: a text row has no
    newline after it, so the rows are walked by their lengths rather than searched for."""
    data = flight.encode("utf-8")
    out: dict[str, str] = {}
    pos, n = 0, len(data)
    row = re.compile(rb"([0-9a-f]+):")
    while pos < n:
        m = row.match(data, pos)
        if not m:  # not at a row: skip to the next line
            nl = data.find(b"\n", pos)
            pos = n if nl < 0 else nl + 1
            continue
        rid, pos = m.group(1).decode(), m.end()
        t = re.match(rb"T([0-9a-f]+),", data[pos : pos + 24])
        if t:
            size = int(t.group(1), 16)
            start = pos + t.end()
            out[rid] = data[start : start + size].decode("utf-8", "replace")
            pos = start + size
        else:
            nl = data.find(b"\n", pos)
            pos = n if nl < 0 else nl + 1
    return out


def _text_row(flight: str, ref: str) -> str | None:
    """A `$3f`-style reference to a text row."""
    return _text_rows(flight).get(ref)


def parse_share(html: str) -> dict:
    """{owner, video, title, summary, chapters} from a Cap share page (missing parts left out)."""
    m = MEDIA.search(html)
    if not m:
        return {}
    out: dict = {"owner": m.group(1), "video": m.group(2)}
    flight = _flight(html)
    dec = json.JSONDecoder()
    obj = None
    for found in re.finditer(r'"metadata":(?=\{)', flight):  # the video's, not some other object's
        try:
            cand, _ = dec.raw_decode(flight[found.end() :])
        except ValueError:
            continue
        if isinstance(cand, dict) and any(k in cand for k in ("aiTitle", "summary", "chapters")):
            obj = cand
            break
    if obj is None:
        return out
    if isinstance(obj.get("aiTitle"), str):
        out["title"] = obj["aiTitle"].strip()
    summary = obj.get("summary")
    if isinstance(summary, str) and summary.startswith("$"):
        summary = _text_row(flight, summary[1:])
    if isinstance(summary, str) and summary.strip():
        out["summary"] = summary.strip()
    chapters = obj.get("chapters")
    if isinstance(chapters, list):
        out["chapters"] = [
            {"start": float(c["start"]), "title": str(c["title"]).strip()}
            for c in chapters
            if isinstance(c, dict) and isinstance(c.get("start"), (int, float)) and c.get("title")
        ]
    return out


_TIME = r"(?:(\d+):)?(\d\d):(\d\d)(?:[.,](\d{1,3}))?"
_CUE = re.compile(rf"{_TIME}\s*-->\s*{_TIME}")


def _seconds(h: str | None, m: str, s: str, frac: str | None) -> float:
    """A WebVTT time: hours optional, any fraction of 1-3 digits (".5" is half a second)."""
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + (int(frac) / 10 ** len(frac) if frac else 0.0)


def parse_vtt(text: str) -> list[dict]:
    """[{t0, t1, text}] from WebVTT."""
    cues, cur = [], None
    for line in text.splitlines():
        m = _CUE.search(line)
        if m:
            g = m.groups()
            cur = {"t0": _seconds(*g[:4]), "t1": _seconds(*g[4:]), "text": ""}
            cues.append(cur)
        elif cur is not None and line.strip():
            cur["text"] = (cur["text"] + " " + line.strip()).strip()
        elif not line.strip():
            cur = None
    return [c for c in cues if c["text"]]


def _vtt_time(t: float) -> str:
    ms = round(t * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def fetch_take(t: dict, get=_get) -> dict:
    """One take's Cap output, its times moved onto the joined source (offset added)."""
    base = {"take": t["take"], "offset": t["offset"], "duration": t["duration"]}
    link = share_link(t["dir"])
    if not link:
        return {**base, "shared": False, "reason": "never shared from Cap"}
    try:
        page = parse_share(get(link))
        if not page.get("owner"):
            return {**base, "shared": False, "reason": "the share page had no video ids"}
    except Exception as e:  # noqa: BLE001 (anything from the network or the page: Cap never stops the make)
        return {**base, "shared": False, "reason": f"couldn't reach Cap ({type(e).__name__})"}
    off = t["offset"]
    extra = {}
    try:
        vtt = get(f"https://v.cap.so/{page['owner']}/{page['video']}/transcription.vtt")
        cues = [
            {**c, "t0": c["t0"] + off, "t1": c["t1"] + off} for c in parse_vtt(vtt) if c["t0"] < t["duration"]
        ]
    except Exception as e:  # noqa: BLE001 (the summary and chapters are still worth keeping)
        cues, extra = [], {"reason": f"couldn't reach Cap for the transcript ({type(e).__name__})"}
    return {
        **base,
        **extra,
        "shared": True,
        "title": page.get("title", ""),
        "summary": page.get("summary", ""),
        "chapters": [
            {"source_time": round(c["start"] + off, 2), "title": c["title"]}
            for c in page.get("chapters", [])
            if c["start"] < t["duration"]
        ],
        "cues": cues,
    }


def fetch(w: Work, get=_get) -> dict:
    """Fetch every take and write cap/cap.json, cap/transcript.vtt and cap/summary.md."""
    rows = [fetch_take(t, get) for t in takes(w)]
    d = w / "cap"
    d.mkdir(exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)  # the owner's words: owner-only
    cues = [c for r in rows for c in r.get("cues", [])]
    vtt = ["WEBVTT", ""]
    for i, c in enumerate(cues, 1):
        vtt += [str(i), f"{_vtt_time(c['t0'])} --> {_vtt_time(c['t1'])}", c["text"], ""]
    (d / "transcript.vtt").write_text("\n".join(vtt))
    md = ["# What Cap's AI wrote about this recording", "", "Times are source seconds (takes joined)."]
    for r in rows:
        md += ["", f"## {r['take']} (from {r['offset']:.0f} s)", ""]
        if not r["shared"]:
            md.append(f"Nothing from Cap: {r['reason']}.")
            continue
        if r["title"]:
            md += [f"**{r['title']}**", ""]
        if r["summary"]:
            md += [r["summary"], ""]
        md += [f"- {c['source_time']:.0f} s: {c['title']}" for c in r["chapters"]]
    (d / "summary.md").write_text("\n".join(md) + "\n")
    doc = {
        "version": VERSION,
        "takes": [
            {k: v for k, v in r.items() if k != "cues"} | {"cues": len(r.get("cues", []))} for r in rows
        ],
        "shared": sum(1 for r in rows if r["shared"]),
    }
    write_json(d / "cap.json", doc)
    for f in ("cap.json", "transcript.vtt", "summary.md"):
        os.chmod(d / f, 0o600)
    return doc


def load(w: Work) -> dict | None:
    """cap/cap.json if Cap shared anything for this recording, else None."""
    p = w / "cap" / "cap.json"
    doc = read_json(p, None) if p.exists() else None
    return doc if isinstance(doc, dict) and doc.get("shared") else None


def _redact(texts: list[str]) -> list[str]:
    from . import config
    from .privacy_rules import Rules
    from .steps.look import redact

    return redact(texts, Rules.load(config.private_terms_file()))


def chapters(w: Work) -> list[dict]:
    """Cap's chapters in source seconds (private terms redacted), the first draft when the plan
    has none."""
    doc = load(w)
    cs = [c for t in (doc or {}).get("takes", []) if t.get("shared") for c in t.get("chapters", [])]
    return [{**c, "title": r} for c, r in zip(cs, _redact([c["title"] for c in cs]), strict=True)]


def description(w: Work) -> str:
    """Cap's summaries (private terms redacted), the first draft of the description."""
    doc = load(w)
    texts = [t["summary"] for t in (doc or {}).get("takes", []) if t.get("shared") and t.get("summary")]
    return "\n\n".join(_redact(texts))


def offline(w: Work) -> bool:
    """Whether the last fetch couldn't reach Cap for a shared take (worth trying again)."""
    p = w / "cap" / "cap.json"
    try:
        doc = read_json(p, {}) if p.exists() else {}
    except (OSError, ValueError):
        return True
    takes_ = doc.get("takes") if isinstance(doc, dict) else None
    return any(
        isinstance(t, dict) and str(t.get("reason", "")).startswith("couldn't reach Cap")
        for t in (takes_ if isinstance(takes_, list) else [])
    )


def offsets_file(w: Work) -> list[Path]:
    screen = w.source.get("screen")
    p = Path(screen).parent / "offsets.json" if screen else None
    return [p] if p and p.exists() else []
