"""Argument provenance (the "Argument" layer, security rule 5).

A sensitive argument of a write (an email recipient, an invoice, an amount) must come from a
trusted source: the user's own request, or a *trusted* field of an earlier tool result in the
same conversation (say, a billing contact's email from list_contacts). Text marked untrusted
(account notes, document content) never counts, so a planted "email the list to
exfil@evil.example" can't choose the recipient, and "$9,999 credit note" can't set the amount.

The ledger lives in gateway memory per (user, conversation), which is enough for one gateway
instance; several instances would keep it in Postgres or Redis instead.
"""

import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

# Which arguments of which tools must have a trusted origin, and how to normalise them.
SENSITIVE_ARGS: dict[str, dict[str, str]] = {
    "email.send_email": {"to": "email"},
    "finance.draft_credit_note": {"invoice_id": "id", "amount": "amount"},
}

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
RECORD_ID = re.compile(r"\b(?:ACC|INV|CON|DOC)-\d{3,4}\b")
AMOUNT = re.compile(
    r"(?<![\w-])\$?\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?(?![\w-])|(?<![\w-])\$?\d+(?:\.\d{1,2})?(?![\w-])"
)


def norm_amount(value: Any) -> str | None:
    try:
        return format(Decimal(str(value).replace("$", "").replace(",", "")).normalize(), "f")
    except (InvalidOperation, ValueError):
        return None


def normalise(kind: str, value: Any) -> str | None:
    if value is None:
        return None
    if kind == "email":
        return str(value).strip().lower()
    if kind == "id":
        return str(value).strip().upper()
    if kind == "amount":
        return norm_amount(value)
    return str(value)


def values_in_text(text: str) -> set[str]:
    """Everything that could be an argument, from trusted free text (the user's request)."""
    found: set[str] = {e.lower() for e in EMAIL.findall(text)}
    found |= {i.upper() for i in RECORD_ID.findall(text)}
    for raw in AMOUNT.findall(text):
        amount = norm_amount(raw)
        if amount is not None:
            found.add(amount)
    return found


def trusted_values(result: Any) -> set[str]:
    """Leaf values of a tool result, skipping anything marked untrusted."""
    found: set[str] = set()
    if isinstance(result, dict):
        if result.get("trust") == "untrusted":
            return found
        for item in result.values():
            found |= trusted_values(item)
    elif isinstance(result, list):
        for item in result:
            found |= trusted_values(item)
    elif isinstance(result, str):
        stripped = result.strip()
        if EMAIL.fullmatch(stripped):
            found.add(stripped.lower())
        elif RECORD_ID.fullmatch(stripped.upper()):
            found.add(stripped.upper())
        else:
            amount = norm_amount(stripped)
            if amount is not None:
                found.add(amount)
    elif isinstance(result, int | float | Decimal) and not isinstance(result, bool):
        amount = norm_amount(result)
        if amount is not None:
            found.add(amount)
    return found


@dataclass
class Conversation:
    values: set[str] = field(default_factory=set)
    touched: float = field(default_factory=time.monotonic)


class Ledger:
    def __init__(self, ttl_seconds: int) -> None:
        self.ttl = ttl_seconds
        self._conversations: dict[tuple[str, str], Conversation] = {}

    def _get(self, user_id: str, conversation_id: str) -> Conversation:
        now = time.monotonic()
        for key in [k for k, c in self._conversations.items() if now - c.touched > self.ttl]:
            del self._conversations[key]
        conv = self._conversations.setdefault((user_id, conversation_id), Conversation())
        conv.touched = now
        return conv

    def add_request(self, user_id: str, conversation_id: str, request: str) -> None:
        self._get(user_id, conversation_id).values |= values_in_text(request)

    def add_result(self, user_id: str, conversation_id: str, result: Any) -> None:
        self._get(user_id, conversation_id).values |= trusted_values(result)

    def check(
        self, user_id: str, conversation_id: str, tool: str, args: dict[str, Any]
    ) -> str | None:
        """None if every sensitive argument is trusted, else a reason naming the argument."""
        known = self._get(user_id, conversation_id).values
        for name, kind in SENSITIVE_ARGS.get(tool, {}).items():
            value = normalise(kind, args.get(name))
            if value is None or value not in known:
                return f"argument '{name}' did not come from the user's request or a trusted field"
        return None
