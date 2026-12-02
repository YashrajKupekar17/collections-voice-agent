-- Post-call audit (compliance/audit.py): what a model found reading each finished call. A record of review,
-- so the app can add rows but never change or remove them.
CREATE TABLE call_audit (
    attempt_id bigint PRIMARY KEY REFERENCES attempt(id),
    model      text NOT NULL,
    findings   jsonb NOT NULL,          -- [{"rule", "quote", "why", "severity", "action"}], quotes checked in code
    dropped    int NOT NULL DEFAULT 0,  -- findings thrown out because their quote isn't in the call
    created_at timestamptz NOT NULL DEFAULT now()
);
REVOKE UPDATE, DELETE, TRUNCATE ON call_audit FROM yk_app;
CREATE TRIGGER call_audit_no_truncate BEFORE TRUNCATE ON call_audit
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Where in the transcript the caller's identity was verified: anything about the loan before it went to
-- someone we didn't know.
ALTER TABLE attempt ADD COLUMN verified_turn int;
