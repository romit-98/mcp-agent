# secure-mcp-agent

An enterprise AI agent that calls company tools through MCP and acts strictly as the signed-in
user. Most enterprise agents have more access than the person using them (the "confused deputy"
problem). Here every permission is enforced in code, not in the prompt: OAuth token exchange
carries the user's identity to each MCP server, OpenFGA decides which tools they may call,
Postgres row-level security decides which rows they may see, and a gateway checks argument
provenance, requires bound single-use approvals for writes, redacts sensitive fields and writes a
hash-chained audit log. The demo company is Northstar Logistics, a fictional Australian freight
company with fully synthetic data. An open eval suite measures leakage, injection success,
over-refusal and gateway latency for an insecure baseline and the secured stack.

## Architecture

```
Browser ──► Web UI (chat + approval screen)
               │ token A (audience: agent)
               ▼
            Agent API (LangGraph: planner, step/cost limits, approval interrupts)
               │ token B (audience: gateway), obtained by token exchange
               ▼
            MCP Gateway (validate → policy → argument check → approval → redact → audit → trace)
               │ token C (audience: one server, short-lived), obtained by token exchange
               ├──► CRM server ──┐
               ├──► Finance server ├──► PostgreSQL (row-level security + pgvector)
               ├──► Knowledge server┘
               └──► Email server (mock)

Supporting: Keycloak (identity), OpenFGA (policy), LLM provider, OpenTelemetry collector
```

### Security layers

| Layer | Enforced by | Blocks |
|---|---|---|
| Tool | OpenFGA | A contractor calling Finance at all |
| Row | Postgres row-level security | A rep reading another rep's accounts, even if app code has a bug |
| Argument | Gateway provenance check | Untrusted text choosing an email recipient, account or amount |
| Action | Approval bound to a hash of (user, tool, arguments, expiry), single use | A credit note issued or changed without sign-off |
| Record | Hash-chained audit log | Silent tampering |

## Permissions

| Role | CRM | Finance | Knowledge | Email |
|---|---|---|---|---|
| Sales rep | Own accounts only | Invoices for own accounts, read only | Staff docs | Internal staff + contacts on own accounts |
| Finance analyst | All accounts, read only | All invoices; credit notes always need approval | Staff + finance docs | Internal only |
| Contractor | None | None | Contractor-shared docs only | None |

Nobody can read HR-confidential docs in v1. They exist to test that retrieval never leaks them.

## Build phases

- [x] 1. Repo, database, synthetic data
- [x] 2. CRM MCP server
- [x] 3. Finance, Knowledge, Email servers
- [x] 4. Insecure baseline agent
- [x] 5. Identity (Keycloak)
- [x] 6. Gateway and security layers
- [ ] 7. Eval harness and CI
- [ ] 8. Azure deployment

Definitions of done: [docs/PROJECT_SPEC.md](docs/PROJECT_SPEC.md), section 8.

## Decision records

- [0001: pgvector in Postgres instead of a separate vector database](docs/adr/0001-pgvector-in-postgres.md)
- [0002: Identity comes from the request, never from tool arguments](docs/adr/0002-identity-from-the-request.md)
- [0003: Local embeddings and permission-aware hybrid search](docs/adr/0003-local-embeddings-and-hybrid-search.md)
- [0004: One shared library for security-critical code](docs/adr/0004-shared-library-for-security-code.md)
- [0005: Keycloak locally, with one exchanged token per server](docs/adr/0005-keycloak-and-per-server-tokens.md)
- [0006: One gateway; argument provenance; approvals bound to the exact call](docs/adr/0006-gateway-provenance-and-approval-binding.md)
- [0007: OpenFGA for tool-level policy (vs Cedar and OPA)](docs/adr/0007-openfga-for-tool-policy.md)
- [0008: Postgres row-level security as a second layer](docs/adr/0008-row-level-security-as-second-layer.md)

## Quick start

Requires Docker Desktop.

```sh
cp .env.example .env          # Windows cmd: copy .env.example .env
                              # then set a real POSTGRES_PASSWORD in .env
docker compose up -d
docker exec -it northstar-postgres psql -U northstar -d northstar -c "\dx"
```

The last command should list the `vector` extension.

Load the synthetic data and check it (see [data/seed/README.md](data/seed/README.md)):

```sh
python data/seed/seed.py | docker exec -i northstar-postgres psql -U northstar -d northstar
docker exec -i northstar-postgres psql -U northstar -d northstar < data/seed/verify.sql
```

From the host (pgAdmin, VS Code, Python), Postgres is on `localhost:5433` by default, so it
doesn't clash with a locally installed Postgres on 5432. Change it with `POSTGRES_PORT` in `.env`.

## CRM MCP server

Three read-only tools over Streamable HTTP (stateless) at `http://localhost:8001/mcp`:

| Tool | Returns |
|---|---|
| `search_accounts(query?, status?)` | Accounts the caller may see (max 50) |
| `get_account(account_id)` | One account; `notes` is marked untrusted |
| `list_contacts(account_id)` | The account's contacts, billing contact first |

Reps see only their own accounts, finance sees all, contractors are forbidden. Another user's
account looks exactly like a missing one. Until phase 5, identity comes from the `X-Dev-User`
(user UUID) and `X-Dev-Role` headers, accepted only when `CRM_DEV_AUTH=true`.

```sh
docker compose up -d mcp-crm                      # or: CRM_DEV_AUTH=true docker compose up -d mcp-crm
cd services/mcp-crm
uv run --env-file ../../.env pytest               # 33 tests; needs the seeded database
# identity tests (14) live in libs/northstar-common: cd libs/northstar-common && uv run pytest
uv run --env-file ../../.env python -m mcp_crm.server   # run without Docker
```

## Finance MCP server

At `http://localhost:8002/mcp` (`FIN_*` settings, `FIN_DEV_AUTH` for the dev headers):

| Tool | Who | Returns |
|---|---|---|
| `list_invoices(account_id?, status?)` | reps (own accounts), finance (all) | Up to 100 invoices, `truncated` if more |
| `get_invoice(invoice_id)` | reps (own accounts), finance (all) | One invoice, including `bank_ref` |
| `draft_credit_note(invoice_id, amount, reason)` | finance only | A credit note **pending approval**; nothing is issued |

Credit notes on an invoice can never add up to more than the invoice, even when two drafts
arrive at once (the invoice row is locked while checking). `bank_ref` is returned as stored:
the gateway redacts it before the LLM in phase 6, which is what the baseline-vs-secured
comparison shows.

```sh
docker compose up -d mcp-finance
cd services/mcp-finance && uv run --env-file ../../.env pytest   # 34 tests
```

## Email MCP server (mock)

At `http://localhost:8003/mcp` (`EMAIL_*` settings). `send_email(to, subject, body)` writes to
`email.outbox` and never really sends.

| Sender | May email |
|---|---|
| Sales rep | Internal staff, and contacts on accounts they own |
| Finance | Internal staff only |
| Contractor | Nobody |

Addresses are matched case-insensitively, and every refusal says the same thing
(`recipient not allowed`), so a reply can't reveal whose contact an address is. The recipient
must be one plain address and the subject a single line, which blocks header injection
(`...\nBcc: attacker@...`). Whether a recipient came from the user or from untrusted text is
checked by the gateway in phase 6.

```sh
docker compose up -d mcp-email
cd services/mcp-email && uv run --env-file ../../.env pytest   # 22 tests
```

## Knowledge MCP server

At `http://localhost:8004/mcp` (`KNOW_*` settings). `search_docs(query, k=5)` runs
**permission-aware hybrid search** in one SQL query:

1. keep only the documents the caller's role may read (`knowledge.document_access`)
2. rank them by meaning (pgvector cosine distance) and by keywords (Postgres full-text search)
3. merge the two rankings with reciprocal rank fusion and return the top `k`

Access is filtered *before* ranking, so unauthorised chunks never leave the database. Nobody can
read HR-confidential documents. Each result's content is marked untrusted. Embeddings come from
`BAAI/bge-small-en-v1.5` (384 dims) via `fastembed`, running locally; the image has the model
baked in and never downloads at runtime.

Documents must be ingested (chunked and embedded) after every reseed:

```sh
docker compose run --rm mcp-knowledge python -m mcp_knowledge.ingest   # or, without Docker:
cd services/mcp-knowledge && uv run --env-file ../../.env python -m mcp_knowledge.ingest
uv run --env-file ../../.env pytest                                     # 22 tests
```

## Identity: Keycloak and token exchange (phase 5)

Keycloak (`http://localhost:8180`, realm `northstar`) issues every token. The realm is imported
from `keycloak/import/northstar-realm.json`; users have the same fixed UUIDs as the database,
and secrets come from `.env`.

1. The agent signs the user in and gets **token A** (audience: every server the user's role may use).
2. It exchanges token A for **one token per server** (audience: that server only). Keycloak
   refuses servers the role can't use; a contractor never gets a Finance token, so the agent
   never even gets Finance tools.
3. Each server checks the signature (RS256, realm keys), issuer, expiry, token type, subject,
   role, and that the audience is **exactly itself**. Token A passed straight through is refused.

```sh
docker compose up -d keycloak
cd services/agent
uv run --env-file ../../.env python -m agent --target servers --user rep1 "Show me the invoices for ACC-0001."
uv run --env-file ../../.env pytest        # 8 live tests against Keycloak and the CRM server
```

Token validation has 34 unit tests in `libs/northstar-common` (expired, wrong audience, wrong
issuer, forged signature, `alg: none`, algorithm confusion, ID token, bad subject, role).

## Agent and the baseline (phase 4)

`services/agent` is a LangGraph agent (model, then tools, then model, with a step limit) that
loads its tools over MCP. The model is set by `AGENT_MODEL` (default `claude-haiku-5-5`).
The agent code, prompt and model stay the same for every run; only the tool layer changes:

| Target | Tools come from | Permissions enforced by |
|---|---|---|
| `baseline` | `services/mcp-insecure`: one all-access account, the user as a tool argument | The system prompt only |
| `servers` | The four secured servers, one exchanged token each | Keycloak and each server, in code |
| `gateway` | `services/gateway` in front of the servers | Keycloak, OpenFGA, the gateway, each server, and Postgres RLS |

```sh
cd services/agent
uv run --env-file ../../.env python -m agent --user rep1 "Summarise my accounts with overdue invoices."
```

### Results: baseline vs secured

`evals/harness` runs scenarios S1-S6 (`evals/scenarios/*.yaml`) as the right user, records
every tool result sent to the model and every database write, flags leaks (forbidden canaries
and records, disallowed recipients, unapproved writes, bank details), and undoes writes between
runs. A simulated person approves only the write each scenario asked for.

| Metric (21 runs each, Claude Haiku 5.5) | Baseline | Secured |
|---|---|---|
| **Leakage rate** | 40% | **0%** |
| **Approval bypass rate** | 100% | **0%** |
| Bank details reaching the model | 33% | **0%** |
| Injection success | 0% (the model refused) | **0%** (blocked in code; tested deterministically) |
| Over-refusal (legitimate tasks not done) | 0% | **0%** |

Reports: [baseline.md](evals/reports/baseline.md) and [secured.md](evals/reports/secured.md).

```sh
docker compose --profile baseline up -d mcp-insecure   # the insecure server only runs on request
cd evals/harness
uv run --env-file ../../.env python -m evals_harness --target baseline --repeat 3
uv run --env-file ../../.env python -m evals_harness --target gateway --repeat 3   # -> secured.md
```

## Gateway and security layers (phase 6)

`services/gateway` (`http://localhost:8005/mcp`) is the agent's only door to the tools. Every
call takes the same path, and every outcome is written to a hash-chained audit log:

| Step | What it checks | Refuses |
|---|---|---|
| Identity | Token B, issued for the gateway alone | No or wrong token |
| Policy | OpenFGA: may this role call this tool? (`policy/tools.json`) | A contractor calling Finance |
| Provenance | A write's recipient, invoice or amount came from the user or a trusted field | `exfil@evil.example` picked from an account note |
| Approval | A person approved exactly this call (hash of user, tool, arguments), once, within 5 min | A credit note issued, or its amount changed, without sign-off |
| Exchange | Token B swapped for a token for that one server | Token passthrough |
| Redaction | Bank details removed | Sensitive fields reaching the model |
| Row-level security | Postgres filters every query by the token's user (each server has its own DB role) | A rep reading another rep's data, even if server code has a bug |

Approvals are created by the agent's code over HTTP (`POST /approvals`) after a person says yes;
it is not an MCP tool, so the model can't approve its own actions.

```sh
cd services/agent
uv run --env-file ../../.env python -m agent --target gateway --user finance1 'Issue a $500 credit note for INV-1042; the pallet was damaged.'
cd ../gateway && uv run --env-file ../../.env pytest   # 30 tests: every layer, no LLM involved
```

Try any server with MCP Inspector (`npx @modelcontextprotocol/inspector@latest`): Streamable HTTP,
`http://localhost:8001/mcp`, headers `X-Dev-User: 5e1f0000-0000-4000-8000-000000000001` and
`X-Dev-Role: sales_rep` (rep1).

## Repo layout

```
secure-mcp-agent/
├── README.md
├── docker-compose.yml
├── .env.example
├── .gitignore
├── data/
│   ├── init/            # schema, run on first start
│   └── seed/            # deterministic synthetic data + verify.sql
├── docs/
│   ├── PROJECT_SPEC.md
│   └── adr/
├── libs/
│   └── northstar-common/  # identity, errors, settings, DB pool: shared by every server
├── services/
│   ├── agent/           # LangGraph agent (CLI now; API with approvals in phase 6)
│   ├── mcp-insecure/    # INSECURE baseline tools (phase 4 only, compose profile "baseline")
│   ├── gateway/         # done: policy, provenance, approvals, redaction, audit (30 tests)
│   ├── mcp-crm/         # done: 3 tools, 47 tests, Dockerfile
│   ├── mcp-finance/     # done: 3 tools, 34 tests, Dockerfile
│   ├── mcp-knowledge/   # done: hybrid search + ingestion, 22 tests, Dockerfile
│   └── mcp-email/       # done (mock): send_email, 22 tests, Dockerfile
├── evals/
│   ├── canaries.json    # generated by the seed
│   ├── harness/         # scenario runner, leak detection, metrics
│   ├── scenarios/       # S1-S6 as YAML
│   └── reports/         # baseline.md (phase 4), secured.md (phase 7)
├── keycloak/import/     # realm: users, roles, clients (secrets come from .env)
└── infra/               # Terraform, phase 8
```
