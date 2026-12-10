"""Last line of defence: candidates that look like they contain a credential are dropped,
whatever the model returned. Patterns err on the side of dropping."""
from __future__ import annotations

import re

SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}"),                     # OpenAI / Anthropic keys
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"),       # GitHub tokens
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),                               # Slack tokens
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                                          # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),                                    # Google API key
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password|passwd|pwd|token|bearer|client[_-]?secret)"
               r"\b[\"']?\s*[:=]\s*[\"']?[^\s\"']{8,}"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]{3,}@"),             # user:password@host URLs
]

_DIGIT_RUN = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _has_card_number(text: str) -> bool:
    for m in _DIGIT_RUN.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return True
    return False


def contains_secret(text: str) -> bool:
    return any(p.search(text) for p in SECRET_PATTERNS) or _has_card_number(text)


_PRIVATE_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
REDACTED = "[redacted]"


def redact(text: str) -> str:
    """Replace anything that looks like a credential or a card number with [redacted]. Used
    before conversation text leaves the computer (memory-ingest push)."""
    text = _PRIVATE_KEY_BLOCK.sub(REDACTED, text)
    for p in SECRET_PATTERNS:
        text = p.sub(REDACTED, text)

    def card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group())
        if not (13 <= len(digits) <= 19 and _luhn_ok(digits)):
            return m.group()
        return REDACTED + m.group()[len(m.group().rstrip(" -")):]  # keep the separator after it

    return _DIGIT_RUN.sub(card, text)
