-- Consent as a record, not a flag: who agreed to which calls, on which number, how, and to what wording.
-- The latest row for a number and channel wins; a revocation is a row too (FCC revocation rules: any
-- reasonable means). Append-only, like the other compliance history.
CREATE TABLE compliance.consent (
    id              bigserial PRIMARY KEY,
    borrower_id     bigint NOT NULL REFERENCES borrower(id),
    phone           text NOT NULL,
    channel         text NOT NULL CHECK (channel IN ('voice', 'sms')),
    granted         boolean NOT NULL,
    source          text NOT NULL,            -- e.g. 'loan_agreement', 'call:812' (revoked on a call)
    wording_version text,
    at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX consent_latest ON compliance.consent (phone, channel, at DESC);
CREATE TRIGGER consent_append_only BEFORE UPDATE OR DELETE ON compliance.consent
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER consent_no_truncate BEFORE TRUNCATE ON compliance.consent
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();
GRANT SELECT, INSERT ON compliance.consent TO yk_app;
GRANT USAGE ON SEQUENCE compliance.consent_id_seq TO yk_app;
