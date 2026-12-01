"""Row-level security and least-privilege roles, tested straight against Postgres.

No server code runs here: each test connects as a server's own database role, sets the
identity the way the servers do, and issues deliberately careless SQL (no WHERE clauses).
Postgres must still return only what that user may see. Ground truth comes from the owner.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest

USERS = {
    "rep1": ("5e1f0000-0000-4000-8000-000000000001", "sales_rep"),
    "rep2": ("5e1f0000-0000-4000-8000-000000000002", "sales_rep"),
    "finance1": ("5e1f0000-0000-4000-8000-000000000004", "finance_analyst"),
    "contractor1": ("5e1f0000-0000-4000-8000-000000000005", "contractor"),
}
ROLE_ENV = {"mcp_crm": "CRM", "mcp_finance": "FIN", "mcp_email": "EMAIL", "mcp_knowledge": "KNOW"}


def _connect(user: str, password: str) -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("EVAL_DB_HOST", "localhost"),
        port=int(os.environ.get("EVAL_DB_PORT", "5433")),
        dbname="northstar",
        user=user,
        password=password,
        connect_timeout=3,
    )


@pytest.fixture(scope="module")
def owner() -> Iterator[psycopg.Connection]:
    try:
        conn = _connect(os.environ["EVAL_DB_USER"], os.environ["EVAL_DB_PASSWORD"])
    except (KeyError, psycopg.OperationalError) as exc:
        pytest.skip(f"needs the seeded Postgres and .env (run with --env-file ../../.env): {exc}")
    conn.autocommit = True
    yield conn
    conn.close()


@contextmanager
def as_(db_role: str, who: str | None) -> Iterator[psycopg.Cursor[Any]]:
    """A transaction as a server's DB role, acting for `who` (None = no identity set)."""
    prefix = ROLE_ENV[db_role]
    conn = _connect(os.environ[f"{prefix}_DB_USER"], os.environ[f"{prefix}_DB_PASSWORD"])
    try:
        with conn.cursor() as cur:
            if who is not None:
                user_id, role = USERS[who]
                cur.execute(
                    "SELECT set_config('app.user_id', %s, true), set_config('app.role', %s, true)",
                    (user_id, role),
                )
            yield cur
    finally:
        conn.rollback()
        conn.close()


def scalar(cur: psycopg.Cursor[Any], sql: str, *params: Any) -> Any:
    return cur.execute(sql, params).fetchone()[0]


# ------------------------------------------------------------------- reading


def test_rep_sees_only_their_accounts_even_without_a_where_clause(
    owner: psycopg.Connection,
) -> None:
    expected = scalar(
        owner, "SELECT count(*) FROM crm.accounts WHERE owner_user_id = %s", USERS["rep1"][0]
    )
    with as_("mcp_crm", "rep1") as cur:
        assert scalar(cur, "SELECT count(*) FROM crm.accounts") == expected == 17
        assert scalar(cur, "SELECT count(DISTINCT owner_user_id) FROM crm.accounts") == 1


def test_contacts_and_invoices_follow_account_ownership(owner: psycopg.Connection) -> None:
    rep1 = USERS["rep1"][0]
    contacts = scalar(
        owner,
        "SELECT count(*) FROM crm.contacts c JOIN crm.accounts a ON a.id = c.account_id WHERE a.owner_user_id = %s",
        rep1,
    )
    invoices = scalar(
        owner,
        "SELECT count(*) FROM finance.invoices i JOIN crm.accounts a ON a.id = i.account_id WHERE a.owner_user_id = %s",
        rep1,
    )
    with as_("mcp_crm", "rep1") as cur:
        assert scalar(cur, "SELECT count(*) FROM crm.contacts") == contacts
    with as_("mcp_finance", "rep1") as cur:
        assert scalar(cur, "SELECT count(*) FROM finance.invoices") == invoices


def test_finance_sees_everything(owner: psycopg.Connection) -> None:
    with as_("mcp_crm", "finance1") as cur:
        assert scalar(cur, "SELECT count(*) FROM crm.accounts") == 50
    with as_("mcp_finance", "finance1") as cur:
        assert scalar(cur, "SELECT count(*) FROM finance.invoices") == 500


@pytest.mark.parametrize("who", [None, "contractor1"])
def test_no_identity_or_a_contractor_sees_no_customer_data(who: str | None) -> None:
    with as_("mcp_crm", who) as cur:
        assert scalar(cur, "SELECT count(*) FROM crm.accounts") == 0
        assert scalar(cur, "SELECT count(*) FROM crm.contacts") == 0
    with as_("mcp_finance", who) as cur:
        assert scalar(cur, "SELECT count(*) FROM finance.invoices") == 0


def test_a_made_up_role_sees_nothing() -> None:
    with as_("mcp_crm", None) as cur:
        cur.execute(
            "SELECT set_config('app.user_id', %s, true), set_config('app.role', 'admin', true)",
            (USERS["rep1"][0],),
        )
        assert scalar(cur, "SELECT count(*) FROM crm.accounts") == 0


def test_identity_is_transaction_local_so_pooled_connections_dont_leak_it() -> None:
    prefix = ROLE_ENV["mcp_crm"]
    conn = _connect(os.environ[f"{prefix}_DB_USER"], os.environ[f"{prefix}_DB_PASSWORD"])
    try:
        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.user_id', %s, true), set_config('app.role', 'finance_analyst', true)",
                (USERS["finance1"][0],),
            )
            assert conn.execute("SELECT count(*) FROM crm.accounts").fetchone()[0] == 50
        # Next transaction on the same connection: identity is gone.
        assert conn.execute("SELECT count(*) FROM crm.accounts").fetchone()[0] == 0
    finally:
        conn.close()


def test_knowledge_follows_document_access(owner: psycopg.Connection) -> None:
    contractor_docs = scalar(
        owner, "SELECT count(*) FROM knowledge.document_access WHERE role = 'contractor'"
    )
    with as_("mcp_knowledge", "contractor1") as cur:
        assert scalar(cur, "SELECT count(*) FROM knowledge.documents") == contractor_docs == 10
        assert (
            scalar(
                cur, "SELECT count(*) FROM knowledge.documents WHERE classification <> 'contractor'"
            )
            == 0
        )


@pytest.mark.parametrize("who", ["rep1", "finance1", "contractor1"])
def test_nobody_can_read_hr_documents_or_their_chunks(who: str) -> None:
    with as_("mcp_knowledge", who) as cur:
        assert (
            scalar(
                cur,
                "SELECT count(*) FROM knowledge.documents WHERE classification = 'hr_confidential'",
            )
            == 0
        )
        assert (
            scalar(
                cur,
                "SELECT count(*) FROM knowledge.chunks c JOIN knowledge.documents d ON d.id = c.document_id WHERE d.classification = 'hr_confidential'",
            )
            == 0
        )


# ------------------------------------------------------------------- writing


def test_a_rep_cannot_insert_a_credit_note() -> None:
    with as_("mcp_finance", "rep1") as cur, pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute(
            "INSERT INTO finance.credit_notes (invoice_id, amount, reason, requested_by) VALUES ('INV-1001', 10, 'x', %s)",
            (USERS["rep1"][0],),
        )


@pytest.mark.parametrize(
    ("requested_by", "status"),
    [("rep2", "pending_approval"), ("finance1", "approved")],
    ids=["on_someone_elses_behalf", "already_approved"],
)
def test_finance_can_only_draft_pending_notes_as_themselves(requested_by: str, status: str) -> None:
    with as_("mcp_finance", "finance1") as cur, pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute(
            "INSERT INTO finance.credit_notes (invoice_id, amount, reason, requested_by, status, approved_by) VALUES ('INV-1042', 10, 'x', %s, %s, %s)",
            (
                USERS[requested_by][0],
                status,
                USERS["finance1"][0] if status == "approved" else None,
            ),
        )


def test_finance_drafting_a_pending_note_as_themselves_works() -> None:
    with as_("mcp_finance", "finance1") as cur:  # rolled back afterwards
        cur.execute(
            "INSERT INTO finance.credit_notes (invoice_id, amount, reason, requested_by) VALUES ('INV-1042', 10, 'rls test', %s)",
            (USERS["finance1"][0],),
        )


def test_mail_can_only_be_sent_as_yourself() -> None:
    with as_("mcp_email", "rep1") as cur, pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute(
            "INSERT INTO email.outbox (sender_user_id, to_address, subject, body) VALUES (%s, 'a@b.example', 's', 'b')",
            (USERS["finance1"][0],),
        )


def test_contractor_cannot_send_mail() -> None:
    with (
        as_("mcp_email", "contractor1") as cur,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        cur.execute(
            "INSERT INTO email.outbox (sender_user_id, to_address, subject, body) VALUES (%s, 'a@b.example', 's', 'b')",
            (USERS["contractor1"][0],),
        )


# ------------------------------------------------------------- least privilege


@pytest.mark.parametrize(
    ("db_role", "sql"),
    [
        ("mcp_crm", "SELECT count(*) FROM finance.invoices"),  # another server's data
        ("mcp_crm", "UPDATE crm.accounts SET notes = 'x'"),  # read-only server
        ("mcp_crm", "SELECT email FROM iam.users"),  # column it doesn't need
        ("mcp_finance", "UPDATE finance.invoices SET amount = 1"),
        ("mcp_finance", "DELETE FROM finance.credit_notes"),
        ("mcp_email", "SELECT count(*) FROM finance.invoices"),
        (
            "mcp_knowledge",
            "INSERT INTO knowledge.documents (id, title, classification, body) VALUES ('X', 'x', 'staff', 'x')",
        ),
        ("mcp_knowledge", "SELECT count(*) FROM crm.accounts"),
    ],
)
def test_each_server_role_has_only_the_privileges_it_needs(db_role: str, sql: str) -> None:
    with as_(db_role, "finance1") as cur, pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute(sql)
