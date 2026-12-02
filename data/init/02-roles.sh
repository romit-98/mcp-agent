#!/usr/bin/env bash
# Runs once, on a fresh database volume, after 01-schema.sql (docker-entrypoint-initdb.d).
# Creates the per-server roles and row-level security (security/rls.sql), then sets each
# role's password from the environment. Re-apply to an existing database with:
#   docker exec -i northstar-postgres bash < data/init/02-roles.sh
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -f /docker-entrypoint-initdb.d/security/rls.sql

for pair in \
    "mcp_crm:${MCP_CRM_DB_PASSWORD:-}" \
    "mcp_finance:${MCP_FINANCE_DB_PASSWORD:-}" \
    "mcp_email:${MCP_EMAIL_DB_PASSWORD:-}" \
    "mcp_knowledge:${MCP_KNOWLEDGE_DB_PASSWORD:-}" \
    "mcp_gateway:${MCP_GATEWAY_DB_PASSWORD:-}"; do
    role="${pair%%:*}"
    password="${pair#*:}"
    if [ -z "$password" ]; then
        echo "02-roles.sh: no password for $role; it can't log in until one is set" >&2
        continue
    fi
    # Via stdin, not -c: psql only substitutes :"var" / :'var' (safely quoted) in scripts.
    printf '%s\n' "ALTER ROLE :\"role\" WITH LOGIN PASSWORD :'password';" |
        psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
            -v role="$role" -v password="$password" > /dev/null
done
echo "02-roles.sh: roles and row-level security in place"
