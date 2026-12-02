"""The one path every tool call takes through the gateway.

    1. identity    token B validated (audience: the gateway only)       -> unauthenticated
    2. policy      OpenFGA: may this role call this tool?               -> forbidden
    3. provenance  writes' sensitive arguments have a trusted origin     -> blocked
    4. approval    writes need a matching, unused, unexpired approval    -> approval required
    5. downstream  token B exchanged for a server-only token C; call
    6. redaction   sensitive fields removed before the result goes back
    7. audit       every outcome above is recorded in the hash chain

Steps 2-4 fail closed. Every refusal is audited with its reason; the caller gets a short,
fixed message that doesn't explain how to get around it.
"""

import base64
import binascii
import json
import logging
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from psycopg_pool import AsyncConnectionPool

from gateway import approvals, audit, downstream
from gateway.canonical import args_hash
from gateway.policy import Policy
from gateway.provenance import Ledger
from gateway.redact import redact
from gateway.settings import Settings
from northstar_common.identity import Identity, identity_from_request
from northstar_common.tokens import validator_for

log = logging.getLogger(__name__)

CONVERSATION_HEADER = "x-conversation-id"
USER_REQUEST_HEADER = "x-user-request"  # base64 of the user's own words, set by agent code


@dataclass
class Gateway:
    settings: Settings
    pool: AsyncConnectionPool
    policy: Policy
    ledger: Ledger


class ApprovalRequired(ToolError):
    """A write that needs a person's yes. The agent's code (not the model) handles this."""

    def __init__(self, tool: str, args: dict[str, Any]) -> None:
        payload = json.dumps({"tool": tool, "args": args}, default=str, sort_keys=True)
        super().__init__(f"approval required: {payload}")


def _headers(ctx: Context) -> dict[str, str]:
    return {k.lower(): v for k, v in (ctx.headers or {}).items()}


def _user_request(headers: dict[str, str]) -> str:
    raw = headers.get(USER_REQUEST_HEADER, "")
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8") if raw else ""
    except (binascii.Error, UnicodeDecodeError):
        return ""


async def handle(gw: Gateway, ctx: Context, tool: str, args: dict[str, Any]) -> Any:
    headers = _headers(ctx)
    a_hash = args_hash(tool, args)
    trace_id = headers.get("traceparent") or headers.get(CONVERSATION_HEADER)

    async def record(user: Identity | None, decision: audit.Decision, reason: str | None) -> None:
        async with gw.pool.connection() as conn:
            await audit.record(
                conn,
                user_id=str(user.user_id) if user else None,
                tool=tool,
                args_hash=a_hash,
                decision=decision,
                reason=reason,
                trace_id=trace_id,
            )

    # 1. identity
    try:
        identity = identity_from_request(
            ctx.headers, dev_auth=False, validator=validator_for(gw.settings)
        )
    except ToolError:
        await record(None, "deny", "unauthenticated")
        raise
    token_b = headers["authorization"].split(" ", 1)[1].strip()
    user_id = str(identity.user_id)
    conversation = headers.get(CONVERSATION_HEADER, "")
    if conversation:
        gw.ledger.add_request(user_id, conversation, _user_request(headers))

    # 2. policy
    if not await gw.policy.allowed(identity, tool):
        await record(identity, "deny", "policy: role may not call this tool")
        raise ToolError("forbidden")

    if tool in approvals.WRITE_TOOLS:
        # 3. provenance
        problem = (
            gw.ledger.check(user_id, conversation, tool, args)
            if conversation
            else "no conversation to check argument provenance against"
        )
        if problem:
            await record(identity, "deny", f"provenance: {problem}")
            raise ToolError(f"blocked: {problem}")
        # 4. approval
        async with gw.pool.connection() as conn:
            approved = await approvals.consume(conn, identity.user_id, tool, args)
        if not approved:
            await record(identity, "pending_approval", "write needs a human approval")
            raise ApprovalRequired(tool, args)

    # 5. downstream
    server, _, server_tool = tool.partition(".")
    try:
        outcome = await downstream.call(gw.settings, server, server_tool, args, token_b)
    except downstream.ExchangeRefused:
        await record(identity, "deny", "identity provider refused a token for this server")
        raise ToolError("forbidden") from None
    if not outcome.ok:
        await record(identity, "allow", f"server refused: {str(outcome.result)[:200]}")
        raise ToolError(str(outcome.result))

    # 6. redaction, then remember trusted values for later provenance checks
    result, redactions = redact(outcome.result)
    if conversation:
        gw.ledger.add_result(user_id, conversation, result)

    # 7. audit
    await record(identity, "allow", f"ok; {redactions} field(s) redacted" if redactions else "ok")
    return result
