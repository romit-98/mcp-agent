# 0008: Postgres row-level security as a second layer behind the application

Status: Accepted (2026-12-02)

## Context

The servers already filter rows in code (`see_all` false by default, `not found` for other
users' records). One bug there, a missing `WHERE` or a wrong flag, and a rep reads another rep's
customers. Security rule 3 also says there must be no all-powerful service account.

## Decision

Each server connects as its own role (`mcp_crm`, `mcp_finance`, `mcp_email`, `mcp_knowledge`,
`mcp_gateway`) with only the grants it needs (column-level on `iam.users`). Row-level security
on 8 tables filters by the caller, set at the start of every transaction from the validated
token with `set_config('app.user_id', …, true)` and `set_config('app.role', …, true)`. The
`true` makes them transaction-local, so a pooled connection can't carry one user's identity into
the next request. With no identity set, these roles see nothing. `read_only`/`read_write` take
`as_user` as a required argument, so no tool can forget it.

## Consequences

Good:
- Proven: three application bugs that previously leaked data (10, 6 and 1 failing tests) leak
  nothing with RLS on. 25 tests probe Postgres directly as each role with `WHERE`-less SQL.
- Writes are constrained too: only finance can insert credit notes, only as themselves, only as
  pending; mail can only be sent as yourself.

Bad:
- Two places express the same rule (code and policy), so they must change together.
- `SELECT … FOR UPDATE` needs `UPDATE` privilege; the Finance draft lock became an advisory lock.
- The table owner bypasses RLS, so seed, ingestion and evals run as the owner by design, and the
  servers never do.
