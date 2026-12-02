"""Reaching the MCP servers: exchange token B for a server-only token C, then call the tool.

The gateway never forwards the token it received (rule 4: no passthrough). Each server gets a
fresh token from Keycloak whose audience is that server alone, for the same user.
"""

import logging
from dataclasses import dataclass
from typing import Any

import httpx2 as httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gateway.settings import Settings

log = logging.getLogger(__name__)

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # noqa: S105 - a URN
ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # noqa: S105 - a URN

SERVERS = {  # gateway prefix -> (Keycloak audience, settings attribute with the URL)
    "crm": ("mcp-crm", "crm_url"),
    "finance": ("mcp-finance", "finance_url"),
    "email": ("mcp-email", "email_url"),
    "knowledge": ("mcp-knowledge", "knowledge_url"),
}


class ExchangeRefused(RuntimeError):
    """Keycloak won't issue a token for that server to this user."""


@dataclass
class Outcome:
    ok: bool
    result: Any  # structured result when ok, error text when not


async def exchange(s: Settings, token_b: str, audience: str) -> str:
    async with httpx.AsyncClient(timeout=60) as http:
        response = await http.post(
            s.keycloak_token_url,
            auth=(s.keycloak_client_id, s.keycloak_client_secret.get_secret_value()),
            data={
                "grant_type": TOKEN_EXCHANGE,
                "subject_token": token_b,
                "subject_token_type": ACCESS_TOKEN,
                "requested_token_type": ACCESS_TOKEN,
                "audience": audience,
            },
        )
    if response.status_code != 200:
        raise ExchangeRefused(response.text[:200])
    return response.json()["access_token"]


async def call(s: Settings, server: str, tool: str, args: dict[str, Any], token_b: str) -> Outcome:
    audience, url_attr = SERVERS[server]
    token_c = await exchange(s, token_b, audience)
    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {token_c}"}, timeout=120) as http,
        Client(streamable_http_client(getattr(s, url_attr), http_client=http)) as client,
    ):
        result = await client.call_tool(tool, args)
    if result.is_error:
        text = " ".join(getattr(b, "text", "") for b in result.content)
        return Outcome(False, text.replace(f"Error executing tool {tool}: ", ""))
    structured = result.structured_content
    if isinstance(structured, dict) and set(structured) == {"result"}:
        structured = structured["result"]  # the SDK wraps non-object results
    return Outcome(True, structured)
