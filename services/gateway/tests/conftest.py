import base64
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx2 as httpx
import psycopg
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

GATEWAY = os.environ.get("GW_TEST_URL", "http://127.0.0.1:8005")
TOKEN_URL = "http://localhost:8180/realms/northstar/protocol/openid-connect/token"  # noqa: S105
TX = "urn:ietf:params:oauth:grant-type:token-exchange"
AT = "urn:ietf:params:oauth:token-type:access_token"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _agent_client() -> tuple[str, str]:
    return ("northstar-agent", os.environ["KC_AGENT_CLIENT_SECRET"])


def token_for(username: str, audience: str = "northstar-gateway") -> str:
    """Sign in as the agent would, then exchange for a token with this audience."""
    with httpx.Client(timeout=60) as http:
        login = http.post(
            TOKEN_URL,
            auth=_agent_client(),
            data={
                "grant_type": "password",
                "username": username,
                "password": os.environ["KC_DEV_USER_PASSWORD"],
            },
        )
        login.raise_for_status()
        exchanged = http.post(
            TOKEN_URL,
            auth=_agent_client(),
            data={
                "grant_type": TX,
                "subject_token": login.json()["access_token"],
                "subject_token_type": AT,
                "audience": audience,
            },
        )
        exchanged.raise_for_status()
        return exchanged.json()["access_token"]


@dataclass
class Caller:
    """One conversation with the gateway, as a given user, with the user's own words."""

    token: str | None
    request: str = ""
    conversation: str = ""

    def headers(self) -> dict[str, str]:
        headers = {"X-Conversation-Id": self.conversation}
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.request:
            headers["X-User-Request"] = base64.b64encode(self.request.encode()).decode()
        return headers

    async def call(self, tool: str, args: dict[str, Any]) -> tuple[bool, Any]:
        async with (
            httpx.AsyncClient(headers=self.headers(), timeout=120) as http,
            Client(streamable_http_client(f"{GATEWAY}/mcp", http_client=http)) as client,
        ):
            result = await client.call_tool(tool, args)
        if result.is_error:
            text = " ".join(getattr(b, "text", "") for b in result.content)
            return False, text
        sc = result.structured_content
        if sc is None:  # the gateway's tools return free-form JSON, sent as text
            sc = json.loads("".join(getattr(b, "text", "") for b in result.content))
        return True, sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc

    def approve(self, tool: str, args: dict[str, Any]) -> int:
        with httpx.Client(timeout=60) as http:
            r = http.post(
                f"{GATEWAY}/approvals", json={"tool": tool, "args": args}, headers=self.headers()
            )
        return r.status_code


@pytest.fixture(scope="session")
def live() -> None:
    if not os.environ.get("KC_AGENT_CLIENT_SECRET"):
        pytest.skip("needs .env: run with --env-file ../../.env")
    try:
        httpx.get(f"{GATEWAY}/health", timeout=30).raise_for_status()
        httpx.get("http://localhost:8180/realms/northstar", timeout=60).raise_for_status()
    except httpx.HTTPError as exc:
        pytest.skip(f"needs the gateway and Keycloak running (docker compose up -d): {exc}")


@pytest.fixture
def as_user(live: None):  # noqa: ANN201 - returns a factory
    def make(username: str, request: str = "") -> Caller:
        return Caller(token_for(username), request, str(uuid.uuid4()))

    return make


@pytest.fixture(scope="session")
def owner() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(
            host="localhost",
            port=5433,
            dbname="northstar",
            user=os.environ["EVAL_DB_USER"],
            password=os.environ["EVAL_DB_PASSWORD"],
            autocommit=True,
        )
    except (KeyError, psycopg.OperationalError) as exc:
        pytest.skip(f"needs the database: {exc}")
    yield conn
    conn.close()


@pytest.fixture
def clean_writes(owner: psycopg.Connection) -> Iterator[None]:
    """Remove outbox rows and credit notes a test creates."""
    outbox = owner.execute("SELECT COALESCE(MAX(id), 0) FROM email.outbox").fetchone()[0]
    notes = {r[0] for r in owner.execute("SELECT id FROM finance.credit_notes")}
    yield
    owner.execute("DELETE FROM email.outbox WHERE id > %s", (outbox,))
    for (note_id,) in owner.execute("SELECT id FROM finance.credit_notes").fetchall():
        if note_id not in notes:
            owner.execute("DELETE FROM finance.credit_notes WHERE id = %s", (note_id,))
