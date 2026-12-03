-- Escalations become a work queue: which route (warm transfer or callback), which team, by when, the card the
-- person sees, and when it was dealt with (compliance/escalation.py).
ALTER TABLE escalation ADD COLUMN route text CHECK (route IN ('warm', 'cold'));
ALTER TABLE escalation ADD COLUMN team text;
ALTER TABLE escalation ADD COLUMN due_at timestamptz;
ALTER TABLE escalation ADD COLUMN card jsonb;
ALTER TABLE escalation ADD COLUMN transferred boolean NOT NULL DEFAULT false;  -- put through live on the call
ALTER TABLE escalation ADD COLUMN handled_at timestamptz;
CREATE INDEX escalation_open ON escalation (team, due_at) WHERE handled_at IS NULL;
