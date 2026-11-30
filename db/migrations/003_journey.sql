-- A dial carries the workflow's key for that round, so a retried dial finds the first attempt instead of calling again.
ALTER TABLE attempt ADD COLUMN dial_key text UNIQUE;

-- A new promise replaces the pending one on the same case.
ALTER TABLE promise DROP CONSTRAINT promise_status_check;
ALTER TABLE promise ADD CONSTRAINT promise_status_check CHECK (status IN ('pending', 'kept', 'broken', 'replaced'));
