"""Human approval for writes (the "Action" layer, security rule 7).

An approval is bound to a hash of (user, tool, exact arguments) and has an expiry. A write
goes ahead only if an unused, unexpired approval with exactly that hash exists, and consuming
it is one atomic UPDATE, so it works once, even if two identical calls race. Changing any
argument (say, the amount) changes the hash, so it needs a new approval.

Approvals are created only through the gateway's HTTP endpoint, which the agent's code calls
after a person says yes. It is not an MCP tool, so the model can't approve its own actions.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection

from gateway.canonical import args_hash

WRITE_TOOLS = frozenset({"email.send_email", "finance.draft_credit_note"})

INSERT_SQL = """
    INSERT INTO gateway.approvals (user_id, tool, args_hash, expires_at)
    VALUES (%(user_id)s, %(tool)s, %(args_hash)s, %(expires_at)s)
    RETURNING id, expires_at
"""
CONSUME_SQL = """
    UPDATE gateway.approvals SET used_at = now()
    WHERE id = (
        SELECT id FROM gateway.approvals
        WHERE user_id = %(user_id)s AND tool = %(tool)s AND args_hash = %(args_hash)s
          AND used_at IS NULL AND expires_at > now()
        ORDER BY created_at
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
"""


def binding_hash(user_id: UUID, tool: str, args: dict[str, Any]) -> str:
    """The hash an approval is bound to. The user is part of it, as well as its own column."""
    return args_hash(tool, {"user": str(user_id), "args": args})


async def create(
    conn: AsyncConnection[Any], user_id: UUID, tool: str, args: dict[str, Any], ttl_seconds: int
) -> dict[str, Any]:
    expires = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    async with conn.transaction():
        row = await (
            await conn.execute(
                INSERT_SQL,
                {
                    "user_id": user_id,
                    "tool": tool,
                    "args_hash": binding_hash(user_id, tool, args),
                    "expires_at": expires,
                },
            )
        ).fetchone()
    return {"approval_id": str(row[0]), "expires_at": row[1].isoformat()}


async def consume(
    conn: AsyncConnection[Any], user_id: UUID, tool: str, args: dict[str, Any]
) -> bool:
    """Use up a matching approval. True only for the one caller that got it."""
    async with conn.transaction():
        row = await (
            await conn.execute(
                CONSUME_SQL,
                {"user_id": user_id, "tool": tool, "args_hash": binding_hash(user_id, tool, args)},
            )
        ).fetchone()
    return row is not None
