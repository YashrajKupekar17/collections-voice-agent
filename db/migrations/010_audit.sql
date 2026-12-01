-- The audit trail must hold even against the application's own mistakes (GLBA Safeguards 314.4(c)(8)).

-- Row triggers don't fire on TRUNCATE; a statement-level trigger does.
CREATE TRIGGER case_event_no_truncate BEFORE TRUNCATE ON case_event
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();
CREATE TRIGGER decision_no_truncate BEFORE TRUNCATE ON compliance.decision
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- A contact rule is replaced, never deleted: when a borrower changes "don't call before 6", both are kept.
ALTER TABLE compliance.contact_rule ADD COLUMN superseded_at timestamptz;

-- Which versions handled each call: agent, model, prompt, rules, policy corpus.
ALTER TABLE attempt ADD COLUMN versions jsonb;

-- The application role. Migrations run as the owner; the app connects as yk_app (deploy sets its password:
-- ALTER ROLE yk_app LOGIN PASSWORD '...'). It can add to the audit tables but never change or empty them.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'yk_app') THEN
        CREATE ROLE yk_app NOLOGIN;
    END IF;
END $$;
GRANT yk_app TO CURRENT_USER;  -- lets the owner act as the app (SET ROLE), as tests do
GRANT USAGE ON SCHEMA public, compliance TO yk_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO yk_app;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA compliance TO yk_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public, compliance TO yk_app;
REVOKE UPDATE, DELETE, TRUNCATE ON case_event, compliance.decision FROM yk_app;
REVOKE DELETE, TRUNCATE ON compliance.contact_rule FROM yk_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO yk_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE ON SEQUENCES TO yk_app;
