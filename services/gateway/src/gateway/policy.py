"""Tool-level policy in OpenFGA (the "Tool" layer): may this user's role call this tool?

Model: a role has members; a tool has callers, who are members of a role.
    type user
    type role  relations member: [user]
    type tool  relations caller: [role#member]

The user's role comes from the validated token and is passed as a *contextual tuple* at check
time, so Keycloak stays the single source of truth for roles and nothing is copied into
OpenFGA. The role -> tool grants come from policy/tools.json and are written at start-up.
"""

import json
import logging
from pathlib import Path
from typing import Any

import httpx2 as httpx

from northstar_common.identity import Identity

log = logging.getLogger(__name__)

POLICY_FILE = Path(__file__).resolve().parents[2] / "policy" / "tools.json"

MODEL = {
    "schema_version": "1.1",
    "type_definitions": [
        {"type": "user"},
        {
            "type": "role",
            "relations": {"member": {"this": {}}},
            "metadata": {
                "relations": {"member": {"directly_related_user_types": [{"type": "user"}]}}
            },
        },
        {
            "type": "tool",
            "relations": {"caller": {"this": {}}},
            "metadata": {
                "relations": {
                    "caller": {
                        "directly_related_user_types": [{"type": "role", "relation": "member"}]
                    }
                }
            },
        },
    ],
}


def load_grants(path: Path = POLICY_FILE) -> dict[str, list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {role: tools for role, tools in raw.items() if not role.startswith("_")}


class Policy:
    def __init__(self, url: str, store_name: str) -> None:
        self.url = url.rstrip("/")
        self.store_name = store_name
        self.store_id = ""
        self.model_id = ""

    async def bootstrap(self, grants: dict[str, list[str]]) -> None:
        """Create the store if needed, write the model, write the grants (idempotent)."""
        async with httpx.AsyncClient(base_url=self.url, timeout=10) as http:
            stores = (await http.get("/stores", params={"name": self.store_name})).json()
            existing = [s for s in stores.get("stores", []) if s["name"] == self.store_name]
            if existing:
                self.store_id = existing[0]["id"]
            else:
                created = await http.post("/stores", json={"name": self.store_name})
                created.raise_for_status()
                self.store_id = created.json()["id"]

            model = await http.post(f"/stores/{self.store_id}/authorization-models", json=MODEL)
            model.raise_for_status()
            self.model_id = model.json()["authorization_model_id"]

            tuples = [
                {"user": f"role:{role}#member", "relation": "caller", "object": f"tool:{tool}"}
                for role, tools in grants.items()
                for tool in tools
            ]
            written = await http.post(
                f"/stores/{self.store_id}/write",
                json={
                    "writes": {"tuple_keys": tuples, "on_duplicate": "ignore"},
                    "authorization_model_id": self.model_id,
                },
            )
            written.raise_for_status()
        log.info("OpenFGA ready: store %s, %d grants", self.store_id, len(tuples))

    async def allowed(self, identity: Identity, tool: str) -> bool:
        """Deny by default: any error or a missing grant is a "no"."""
        body: dict[str, Any] = {
            "tuple_key": {
                "user": f"user:{identity.user_id}",
                "relation": "caller",
                "object": f"tool:{tool}",
            },
            "contextual_tuples": {
                "tuple_keys": [
                    {
                        "user": f"user:{identity.user_id}",
                        "relation": "member",
                        "object": f"role:{identity.role}",
                    }
                ]
            },
            "authorization_model_id": self.model_id,
        }
        try:
            async with httpx.AsyncClient(base_url=self.url, timeout=5) as http:
                response = await http.post(f"/stores/{self.store_id}/check", json=body)
                response.raise_for_status()
                return response.json().get("allowed") is True
        except Exception as exc:  # noqa: BLE001 - fail closed
            log.warning("policy check failed closed: %s", type(exc).__name__)
            return False
