-- Outbox jobs are claimed with a lease (River's pattern): a worker marks the job running and commits, then
-- calls the provider with no lock held. A worker that dies leaves the job running; when the lease runs out,
-- another worker takes it again.
ALTER TABLE outbox DROP CONSTRAINT outbox_status_check;
ALTER TABLE outbox ADD CONSTRAINT outbox_status_check CHECK (status IN ('pending', 'running', 'done', 'dead'));
ALTER TABLE outbox ADD COLUMN locked_until timestamptz;
CREATE INDEX outbox_due ON outbox (next_try_at) WHERE status = 'pending';
