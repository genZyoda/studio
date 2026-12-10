"""What counts as private on screen.

Each rule looks at one line of OCR text and says what it found and how sure it is:

  auto    obvious and cheap to hide: blurred automatically (the owner can undo it)
  review  might be private: the owner confirms or dismisses it in the report

Secret values are never stored: a hit keeps its kind, a short label and a masked preview.
Extra local-only terms (names, places) come from a private file outside any repository; see
config.private_terms_file().
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

AUTO, REVIEW = "auto", "review"


@dataclass(frozen=True)
class Hit:
    kind: str
    severity: str
    label: str
    masked: str


def mask(value: str) -> str:
    v = value.strip()
    if len(v) <= 4:
        return "•" * len(v)
    return f"{v[:2]}{'•' * min(8, len(v) - 2)} ({len(v)} chars)"


# ----------------------------------------------------------------------------- patterns

TOKEN_PATTERNS: list[tuple[str, re.Pattern]] = [
    (name, re.compile(rx))
    for name, rx in [
        ("openai/anthropic-style key", r"\bsk-[A-Za-z0-9_\-]{16,}"),
        ("stripe key", r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}"),
        ("webhook secret", r"\bwhsec_[A-Za-z0-9]{10,}"),
        ("github token", r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
        ("slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
        ("aws key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("google key", r"\bAIza[0-9A-Za-z_\-]{30,}"),
        ("gitlab token", r"\bglpat-[A-Za-z0-9_\-]{16,}"),
        ("npm token", r"\bnpm_[A-Za-z0-9]{30,}"),
        ("hugging face token", r"\bhf_[A-Za-z0-9]{30,}"),
        ("jwt", r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}"),
        ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY"),
        ("bearer token", r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
        (
            "secret in url",
            r"(?i)[?&#](?:api[_-]?key|key|token|access_token|secret|password|auth|sig|signature|code|session)=[^&\s]{6,}",
        ),
        (
            "secret assignment",
            r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|client[_-]?secret)\s*[:=]\s*['\"]?[^\s'\"]{6,}",
        ),
    ]
]

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
UUID = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
LONG_HEX = re.compile(r"(?i)\b[0-9a-f]{24,}\b")
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
STREET = re.compile(
    r"(?i)\b\d{1,6}\s+(?:[A-Z][a-z]+\s+){1,4}(?:st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|ln|lane|way|ct|court|pl|place|ter|terrace|hwy|highway)\b\.?"
)
CITY_STATE_ZIP = re.compile(r"\b[A-Z][a-zA-Z]+,?\s+[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")
URL = re.compile(
    r"(?i)\b(?:https?://)?((?:[a-z0-9\-]+\.)+[a-z]{2,}|localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(/[^\s]*)?"
)
PRIVATE_HOSTS = re.compile(
    r"(?i)(^localhost$|^127\.|^10\.|^192\.168\.|^172\.(1[6-9]|2\d|3[01])\.|\.local$|\.internal$|\.lan$|\.test$|"
    r"workers\.dev$|pages\.dev$|vercel\.app$|netlify\.app$|ngrok|trycloudflare\.com$|\.ts\.net$|herokuapp\.com$)"
)
# Generic words that often sit next to private information. Not personal: anyone's list.
SENSITIVE_WORDS = re.compile(
    r"(?i)\b(billing|invoice|payment (?:failed|method)|credit card|card ending|bank account|routing number|"
    r"social security|ssn|salary|passkey|keychain|recovery code|backup code|one-time code|2fa|password|"
    r"date of birth|passport|driver'?s licen[cs]e|home address)\b"
)

TOKEN_CHARS = re.compile(r"[A-Za-z0-9_\-+/=]{24,}")


def _entropy(s: str) -> float:
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def _looks_random(tok: str) -> bool:
    if "/" in tok and tok.count("/") > 1:  # a path, not a token
        return False
    has_digit = any(c.isdigit() for c in tok)
    has_upper = any(c.isupper() for c in tok)
    has_lower = any(c.islower() for c in tok)
    if not (has_digit and (has_upper or has_lower)):
        return False
    return _entropy(tok) >= 3.6


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


# ----------------------------------------------------------------------------- optional detectors


def _detect_secrets_hits(line: str) -> list[str]:
    """Named token detectors from Yelp's detect-secrets (entropy and keyword plugins excluded:
    they flag ordinary words when fed one line at a time)."""
    try:
        from detect_secrets.core.scan import scan_line
        from detect_secrets.settings import default_settings
    except ImportError:
        return []
    skip = ("High Entropy", "Secret Keyword")
    with default_settings():
        return sorted({s.type for s in scan_line(line) if not any(k in s.type for k in skip)})


def _phone_hits(line: str) -> list[str]:
    try:
        import phonenumbers
    except ImportError:
        return []
    found = []
    for m in phonenumbers.PhoneNumberMatcher(line, "US", leniency=phonenumbers.Leniency.VALID):
        found.append(m.raw_string)
    return found


# ----------------------------------------------------------------------------- the classifier


@dataclass
class Rules:
    private_terms: list[tuple[re.Pattern, str, int]]  # (pattern, severity, its number in the list)

    @classmethod
    def load(cls, path: Path | None) -> Rules:
        terms = []
        for n, (raw, sev) in enumerate(term_lines(path), 1):
            try:
                terms.append((re.compile(raw, re.I), sev, n))
            except re.error:
                terms.append((re.compile(re.escape(raw), re.I), sev, n))
        return cls(terms)

    def classify(self, line: str) -> list[Hit]:
        hits: list[Hit] = []
        for name, rx in TOKEN_PATTERNS:
            for m in rx.finditer(line):
                hits.append(Hit("secret", AUTO, name, mask(m.group(0))))
        for name in _detect_secrets_hits(line):
            hits.append(Hit("secret", AUTO, name.lower(), mask(line)))
        for m in EMAIL.finditer(line):
            hits.append(Hit("email", AUTO, "email address", mask(m.group(0))))
        for m in UUID.finditer(line):
            hits.append(Hit("id", AUTO, "uuid (account or database id)", mask(m.group(0))))
        for m in LONG_HEX.finditer(line):
            if not UUID.search(m.group(0)):
                hits.append(Hit("id", AUTO, "long hex id", mask(m.group(0))))
        for m in TOKEN_CHARS.finditer(line):
            tok = m.group(0)
            if _looks_random(tok) and not any(h.kind in ("secret", "id") for h in hits):
                hits.append(Hit("secret", AUTO, "random-looking token", mask(tok)))
        for m in CARD.finditer(line):
            digits = re.sub(r"\D", "", m.group(0))
            if 13 <= len(digits) <= 19 and _luhn(digits):
                hits.append(Hit("card", AUTO, "card number", mask(digits)))
        for raw in _phone_hits(line):
            hits.append(Hit("phone", AUTO, "phone number", mask(raw)))
        for m in STREET.finditer(line):
            hits.append(Hit("address", REVIEW, "street address", mask(m.group(0))))
        for m in CITY_STATE_ZIP.finditer(line):
            hits.append(Hit("address", REVIEW, "city/state/zip", mask(m.group(0))))
        for m in URL.finditer(line):
            host = m.group(1) or ""
            if PRIVATE_HOSTS.search(host):
                hits.append(Hit("url", REVIEW, "private or preview URL", mask(m.group(0))))
        for m in SENSITIVE_WORDS.finditer(line):
            hits.append(Hit("sensitive", REVIEW, m.group(0).lower(), ""))
        for rx, sev, n in self.private_terms:
            if rx.search(line):
                # Which term, by its number in the list: the term itself stays in the owner's file.
                hits.append(Hit("private term", sev, f"private term {n}", ""))
        return _dedupe(hits)


def term_lines(path: Path | None) -> list[tuple[str, str]]:
    """The private terms file's entries in order: (pattern, severity). Blank lines and comments
    don't count, so "private term 3" is the third entry."""
    out = []
    if path and Path(path).exists():
        for raw in Path(path).read_text().splitlines():
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            out.append((raw.lstrip("!").strip(), AUTO if raw.startswith("!") else REVIEW))
    return out


def _dedupe(hits: Iterable[Hit]) -> list[Hit]:
    seen, out = set(), []
    for h in hits:
        key = (h.kind, h.label, h.masked)
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


def line_severity(hits: list[Hit]) -> str | None:
    if not hits:
        return None
    return AUTO if any(h.severity == AUTO for h in hits) else REVIEW
