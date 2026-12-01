import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mcp_finance.settings import get_settings
from northstar_common.serve import use_selector_loop_on_windows

use_selector_loop_on_windows()

REPO_ROOT = Path(__file__).resolve().parents[3]
TEST_REASON_PREFIX = "pytest:"


@pytest.fixture
def anyio_backend() -> str:
    """Run async tests (marked @pytest.mark.anyio) on asyncio."""
    return "asyncio"


@pytest.fixture(scope="session")
def manifest() -> dict[str, Any]:
    """The seed's canary manifest: users, canaries, scenario record IDs."""
    return json.loads((REPO_ROOT / "evals" / "canaries.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def db() -> psycopg.Connection:
    """Connects as the table owner (EVAL_DB_*), so expected results are never RLS-filtered."""
    try:
        s = get_settings()
        conn = psycopg.connect(
            host=s.db_host,
            port=s.db_port,
            dbname=s.db_name,
            user=os.environ["EVAL_DB_USER"],
            password=os.environ["EVAL_DB_PASSWORD"],
            connect_timeout=3,
            autocommit=True,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means "no DB here"
        pytest.skip(f"needs the seeded Postgres (run with --env-file ../../.env): {exc}")
    return conn


@pytest.fixture
def clean_credit_notes(db: psycopg.Connection) -> Iterator[None]:
    """Remove credit notes the tests create (reason starts with 'pytest:'), before and after."""
    cleanup = "DELETE FROM finance.credit_notes WHERE reason LIKE %s"
    db.execute(cleanup, (f"{TEST_REASON_PREFIX}%",))
    yield
    db.execute(cleanup, (f"{TEST_REASON_PREFIX}%",))
