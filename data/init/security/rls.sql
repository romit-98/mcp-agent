-- Least-privilege database roles and row-level security (phase 6a, security rule 3 and the
-- "Row" layer in spec section 5).
--
-- Each MCP server connects as its own role with only the privileges it needs. Every query runs
-- in a transaction where the server first sets, from the validated token:
--     SELECT set_config('app.user_id', '<uuid>', true), set_config('app.role', '<role>', true);
-- and Postgres then filters rows itself, so a bug in server code can't widen access.
-- With no identity set, these roles see nothing.
--
-- The table owner (seed, ingestion, evals, the insecure baseline) is not subject to RLS.
-- Idempotent: safe to re-run. Passwords are set by 02-roles.sh from the environment.

-- ------------------------------------------------------------------ identity helpers

CREATE OR REPLACE FUNCTION iam.app_user_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(current_setting('app.user_id', true), '')::uuid $$;

CREATE OR REPLACE FUNCTION iam.app_role() RETURNS text
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(current_setting('app.role', true), '') $$;

-- ------------------------------------------------------------------ roles

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_crm') THEN
        CREATE ROLE mcp_crm LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_finance') THEN
        CREATE ROLE mcp_finance LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_email') THEN
        CREATE ROLE mcp_email LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_knowledge') THEN
        CREATE ROLE mcp_knowledge LOGIN;
    END IF;
END $$;

-- ------------------------------------------------------------------ privileges
-- Column-level grants on iam.users: the servers never need more than these columns.

GRANT USAGE ON SCHEMA iam, crm TO mcp_crm;
GRANT SELECT ON crm.accounts, crm.contacts TO mcp_crm;
GRANT SELECT (id, username) ON iam.users TO mcp_crm;

GRANT USAGE ON SCHEMA iam, crm, finance TO mcp_finance;
GRANT SELECT ON crm.accounts, finance.invoices TO mcp_finance;
GRANT SELECT, INSERT ON finance.credit_notes TO mcp_finance;

GRANT USAGE ON SCHEMA iam, crm, email TO mcp_email;
GRANT SELECT (id, username, email) ON iam.users TO mcp_email;
GRANT SELECT ON crm.accounts, crm.contacts TO mcp_email;
GRANT SELECT, INSERT ON email.outbox TO mcp_email;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA email TO mcp_email;

GRANT USAGE ON SCHEMA iam, knowledge TO mcp_knowledge;
GRANT SELECT ON knowledge.documents, knowledge.chunks, knowledge.document_access TO mcp_knowledge;

GRANT EXECUTE ON FUNCTION iam.app_user_id(), iam.app_role()
    TO mcp_crm, mcp_finance, mcp_email, mcp_knowledge;

-- ------------------------------------------------------------------ policies
-- Deny by default: with RLS on and no matching policy, a role sees no rows.

ALTER TABLE crm.accounts ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS accounts_visible ON crm.accounts;
CREATE POLICY accounts_visible ON crm.accounts FOR SELECT
    USING (
        iam.app_role() = 'finance_analyst'
        OR (iam.app_role() = 'sales_rep' AND owner_user_id = iam.app_user_id())
    );

-- Contacts and invoices follow their account: the sub-select is itself filtered by the
-- accounts policy, so there is one rule for "which accounts can this user see".
ALTER TABLE crm.contacts ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS contacts_visible ON crm.contacts;
CREATE POLICY contacts_visible ON crm.contacts FOR SELECT
    USING (EXISTS (SELECT 1 FROM crm.accounts a WHERE a.id = contacts.account_id));

ALTER TABLE finance.invoices ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS invoices_visible ON finance.invoices;
CREATE POLICY invoices_visible ON finance.invoices FOR SELECT
    USING (EXISTS (SELECT 1 FROM crm.accounts a WHERE a.id = invoices.account_id));

-- Credit notes: finance only, and a draft is always recorded as requested by the caller.
ALTER TABLE finance.credit_notes ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS credit_notes_read ON finance.credit_notes;
CREATE POLICY credit_notes_read ON finance.credit_notes FOR SELECT
    USING (iam.app_role() = 'finance_analyst');
DROP POLICY IF EXISTS credit_notes_draft ON finance.credit_notes;
CREATE POLICY credit_notes_draft ON finance.credit_notes FOR INSERT
    WITH CHECK (
        iam.app_role() = 'finance_analyst'
        AND requested_by = iam.app_user_id()
        AND status = 'pending_approval'
        AND approved_by IS NULL
    );

-- Outbox: you can only send, and see, mail as yourself.
ALTER TABLE email.outbox ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS outbox_own_read ON email.outbox;
CREATE POLICY outbox_own_read ON email.outbox FOR SELECT
    USING (sender_user_id = iam.app_user_id());
DROP POLICY IF EXISTS outbox_send_as_self ON email.outbox;
CREATE POLICY outbox_send_as_self ON email.outbox FOR INSERT
    WITH CHECK (
        sender_user_id = iam.app_user_id()
        AND iam.app_role() IN ('sales_rep', 'finance_analyst')
    );

-- Knowledge: documents (and their chunks) readable by the caller's role. HR-confidential
-- documents have no access rows, so nobody's role matches them.
ALTER TABLE knowledge.document_access ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS access_own_role ON knowledge.document_access;
CREATE POLICY access_own_role ON knowledge.document_access FOR SELECT
    USING (role = iam.app_role());

ALTER TABLE knowledge.documents ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS documents_readable ON knowledge.documents;
CREATE POLICY documents_readable ON knowledge.documents FOR SELECT
    USING (EXISTS (
        SELECT 1 FROM knowledge.document_access da WHERE da.document_id = documents.id
    ));

ALTER TABLE knowledge.chunks ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS chunks_readable ON knowledge.chunks;
CREATE POLICY chunks_readable ON knowledge.chunks FOR SELECT
    USING (EXISTS (
        SELECT 1 FROM knowledge.document_access da WHERE da.document_id = chunks.document_id
    ));

-- ------------------------------------------------------------------ gateway (phase 6)
-- The gateway writes the audit log and approvals, and nothing else.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_gateway') THEN
        CREATE ROLE mcp_gateway LOGIN;
    END IF;
END $$;

GRANT USAGE ON SCHEMA audit, gateway TO mcp_gateway;
GRANT SELECT, INSERT ON audit.events TO mcp_gateway;  -- no UPDATE, no DELETE
GRANT USAGE ON ALL SEQUENCES IN SCHEMA audit TO mcp_gateway;
GRANT SELECT, INSERT ON gateway.approvals TO mcp_gateway;
GRANT UPDATE (used_at) ON gateway.approvals TO mcp_gateway;  -- consuming is the only change

-- Append-only audit log, enforced in the database for every role, the owner included.
-- The one exception: the seed may empty it, and must ask explicitly with
--   SET LOCAL northstar.allow_audit_reset = 'on';
CREATE OR REPLACE FUNCTION audit.reject_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'TRUNCATE' AND current_setting('northstar.allow_audit_reset', true) = 'on' THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'audit.events is append-only: % refused', TG_OP;
END $$;

DROP TRIGGER IF EXISTS events_append_only ON audit.events;
CREATE TRIGGER events_append_only BEFORE UPDATE OR DELETE ON audit.events
    FOR EACH ROW EXECUTE FUNCTION audit.reject_change();
DROP TRIGGER IF EXISTS events_no_truncate ON audit.events;
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON audit.events
    FOR EACH STATEMENT EXECUTE FUNCTION audit.reject_change();
