# 0007: OpenFGA for tool-level policy (vs Cedar and OPA)

Status: Accepted (2026-12-02)

## Context

The gateway needs one question answered before every call: may this user, in this role, call
this tool? The answer must live outside the model (rule 1), fail closed, and be easy to change
and to audit. Later versions add per-resource rules (this user may email *this* account's
contacts), so the engine should grow from roles into relationships.

## Options

| Option | For | Against |
|---|---|---|
| **OpenFGA** (Zanzibar-style relationships) | Models "role members can call tool" directly and grows into per-resource relationships; contextual tuples let the role come from the token; fast check API; CNCF project | Another service; relationship modelling is a new way of thinking |
| Cedar (policy language) | Very readable policies; formally analysable; can be embedded as a library | Relationships between users and resources must be passed in on every call |
| OPA / Rego | General-purpose; widely used for infrastructure policy | Rego is harder to read and review; nothing built in for relationships |
| `if role == ...` in code | No extra service | Rules spread through code; no single place to audit or change |

## Decision

OpenFGA 1.23 (in-memory store for v1). Model: `role` has `member`s, `tool` has `caller`s who are
`role#member`. Grants live in `services/gateway/policy/tools.json` and are written at gateway
start-up. The user's role is a contextual tuple from the validated token, so Keycloak stays the
only source of roles. Any error or missing grant is a "no".

## Consequences

Good:
- A contractor calling Finance is refused before anything else runs (tested), and the refusal is
  audited with its reason.
- The grant table is one reviewable file.

Bad:
- Tuples removed from `tools.json` aren't deleted from a running store (fine for an in-memory
  store that's rebuilt at start-up; a persistent store needs a sync).
- Three layers now say "contractor, no Finance" (Keycloak, OpenFGA, the server). That's
  deliberate defence in depth, but a change to the rules must touch all three.
