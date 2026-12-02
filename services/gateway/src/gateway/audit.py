"""Hash-chained audit log (the "Record" layer, security rule 8).

Every tool call through the gateway (allowed, denied, waiting for approval, or failed
downstream) becomes one row in audit.events. Each row's hash covers its own fields and the
previous row's hash, so changing, removing or reordering any row breaks every hash after it.
The table is append-only in the database itself (triggers + no UPDATE/DELETE grant).
"""

from datetime import UTC, datetime
from typing import Any, Literal

from psycopg import AsyncConnection, Connection

from gateway.canonical import canonical_json, sha256_hex

Decision = Literal["allow", "deny", "pending_approval"]

# One writer at a time, so two calls can't both chain onto the same previous hash.
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('audit.events'))"
LAST_HASH_SQL = "SELECT hash FROM audit.events ORDER BY id DESC LIMIT 1"
INSERT_SQL = """
    INSERT INTO audit.events
        (ts, user_id, tool, args_hash, decision, reason, trace_id, prev_hash, hash)
    VALUES (%(ts)s, %(user_id)s, %(tool)s, %(args_hash)s, %(decision)s, %(reason)s,
            %(trace_id)s, %(prev_hash)s, %(hash)s)
"""


def event_hash(fields: dict[str, Any], prev_hash: str | None) -> str:
    return sha256_hex((prev_hash or "") + canonical_json(fields))


def _fields(
    ts: datetime,
    user_id: str | None,
    tool: str,
    args_hash: str,
    decision: str,
    reason: str | None,
    trace_id: str | None,
) -> dict[str, Any]:
    return {
        "ts": ts.astimezone(UTC).isoformat(timespec="microseconds"),
        "user_id": user_id,
        "tool": tool,
        "args_hash": args_hash,
        "decision": decision,
        "reason": reason,
        "trace_id": trace_id,
    }


async def record(
    conn: AsyncConnection[Any],
    *,
    user_id: str | None,
    tool: str,
    args_hash: str,
    decision: Decision,
    reason: str | None,
    trace_id: str | None,
) -> str:
    ts = datetime.now(UTC)
    fields = _fields(ts, user_id, tool, args_hash, decision, reason, trace_id)
    async with conn.transaction():
        await conn.execute(LOCK_SQL)
        row = await (await conn.execute(LAST_HASH_SQL)).fetchone()
        prev = row[0] if row else None
        digest = event_hash(fields, prev)
        await conn.execute(INSERT_SQL, {**fields, "ts": ts, "prev_hash": prev, "hash": digest})
    return digest


def verify_chain(conn: Connection[Any]) -> tuple[bool, int, str]:
    """Recompute every hash in order. Returns (intact, rows checked, problem if any)."""
    rows = conn.execute(
        "SELECT id, ts, user_id, tool, args_hash, decision, reason, trace_id, prev_hash, hash "
        "FROM audit.events ORDER BY id"
    ).fetchall()
    prev: str | None = None
    for row in rows:
        id_, ts, user_id, tool, a_hash, decision, reason, trace_id, prev_hash, digest = row
        if prev_hash != prev:
            return False, id_, f"event {id_}: link to previous event broken"
        fields = _fields(
            ts, str(user_id) if user_id else None, tool, a_hash, decision, reason, trace_id
        )
        if event_hash(fields, prev) != digest:
            return False, id_, f"event {id_}: contents don't match its hash"
        prev = digest
    return True, len(rows), ""
