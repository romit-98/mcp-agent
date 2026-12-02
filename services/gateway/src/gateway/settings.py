"""Gateway settings, read from GW_* environment variables."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict

from northstar_common.settings import ServiceSettings


class Settings(ServiceSettings):
    model_config = SettingsConfigDict(env_prefix="GW_", extra="ignore", populate_by_name=True)

    port: int = 8005
    oidc_audience: str = "northstar-gateway"  # token B: issued for the gateway alone

    # Token exchange: the gateway trades token B for one token per server (token C).
    keycloak_token_url: str = "http://localhost:8180/realms/northstar/protocol/openid-connect/token"  # noqa: S105
    keycloak_client_id: str = "northstar-gateway"
    keycloak_client_secret: SecretStr = Field(
        SecretStr(""), validation_alias="KC_GATEWAY_CLIENT_SECRET"
    )

    crm_url: str = "http://127.0.0.1:8001/mcp"
    finance_url: str = "http://127.0.0.1:8002/mcp"
    email_url: str = "http://127.0.0.1:8003/mcp"
    knowledge_url: str = "http://127.0.0.1:8004/mcp"

    openfga_url: str = "http://127.0.0.1:8280"
    openfga_store: str = "northstar"
    policy_file: str | None = None  # default: services/gateway/policy/tools.json

    approval_ttl_seconds: int = 300  # an approval is valid for 5 minutes, once
    ledger_ttl_seconds: int = 1800  # provenance kept per conversation for 30 minutes


@lru_cache
def get_settings() -> Settings:
    return Settings()
