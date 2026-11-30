-- What a call leaves behind for the next one (D-021).

-- The transcript and whether the borrower was verified: a fact is only taken from a verified call.
ALTER TABLE attempt ADD COLUMN verified boolean NOT NULL DEFAULT false;
ALTER TABLE attempt ADD COLUMN transcript jsonb;

-- Facts the borrower told us that no other system holds. One current row per field; a newer statement
-- supersedes the old row instead of deleting it, so we can show what we knew when (Zep/Graphiti style).
CREATE TABLE borrower_fact (
    id            bigserial PRIMARY KEY,
    borrower_id   bigint NOT NULL REFERENCES borrower(id),
    field         text NOT NULL,        -- a name from memory/fields.yaml, checked in code: new fields need no migration
    value         jsonb NOT NULL,
    quote         text NOT NULL,        -- the borrower's own words, checked against the transcript
    attempt_id    bigint NOT NULL REFERENCES attempt(id),
    said_at       timestamptz NOT NULL,
    superseded_at timestamptz
);

CREATE UNIQUE INDEX one_current_fact ON borrower_fact (borrower_id, field) WHERE superseded_at IS NULL;
CREATE INDEX fact_by_said_at ON borrower_fact (said_at);
