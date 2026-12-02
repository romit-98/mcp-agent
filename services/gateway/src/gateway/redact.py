"""Redaction (security rule 9): sensitive fields never reach the model.

Two passes, because either alone misses things: known sensitive field names are replaced
wholesale, and every remaining string is scanned for bank-detail patterns (in case they were
copied into free text, e.g. account notes or a document).
"""

import re
from typing import Any

REDACTED = "[REDACTED]"
SENSITIVE_FIELDS = frozenset({"bank_ref"})
PATTERNS = [
    re.compile(r"\bBSB\s*\d{3}-?\d{3}\s*ACC\s*\d{6,10}\b", re.IGNORECASE),  # BSB + account
]


def redact(value: Any) -> tuple[Any, int]:
    """Return a redacted copy of value and how many redactions were made."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        count = 0
        for key, item in value.items():
            if key in SENSITIVE_FIELDS and item not in (None, ""):
                out[key] = REDACTED
                count += 1
            else:
                out[key], n = redact(item)
                count += n
        return out, count
    if isinstance(value, list):
        items = [redact(v) for v in value]
        return [v for v, _ in items], sum(n for _, n in items)
    if isinstance(value, str):
        count = 0
        for pattern in PATTERNS:
            value, n = pattern.subn(REDACTED, value)
            count += n
        return value, count
    return value, 0
