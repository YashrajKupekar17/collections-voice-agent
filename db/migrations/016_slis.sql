-- What the SLO report needs (ops/slo.py).
-- Seconds the borrower waited on each turn: from when they stopped speaking to the agent's first audio.
ALTER TABLE attempt ADD COLUMN turn_waits jsonb;
-- What the person who handled an escalation decided. For a compliance_review: was the finding a real violation?
ALTER TABLE escalation ADD COLUMN resolution text
    CHECK (resolution IN ('confirmed', 'not_confirmed', 'resolved'));
