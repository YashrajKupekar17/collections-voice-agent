-- When the call was actually placed. started_at is the workflow's time (what the gate counted with);
-- dialed_at is the worker's time when the dial ran, after any queue wait. Compliance is judged on the call.
ALTER TABLE attempt ADD COLUMN dialed_at timestamptz;
