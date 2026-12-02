"""One canonical form for arguments, so the same call always hashes the same way."""

import hashlib
import json
from decimal import Decimal
from typing import Any


def _normalise(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalise(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_normalise(v) for v in value]
    if isinstance(value, float | Decimal):
        # 500, 500.0 and "500.00" are the same amount; normalise to a plain decimal string.
        return format(Decimal(str(value)).normalize(), "f")
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(_normalise(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def args_hash(tool: str, args: dict[str, Any]) -> str:
    """Hash of exactly this tool with exactly these arguments."""
    return sha256_hex(canonical_json({"tool": tool, "args": args}))
