-- At most one live promise per case, enforced by the database, not only by the code that replaces the old one.
-- Rows written before the case lock (db/store.py) can already break it: keep the newest pending promise per
-- case and mark the older ones replaced, as the code would have.
UPDATE promise p SET status = 'replaced'
WHERE status = 'pending'
  AND EXISTS (SELECT 1 FROM promise q WHERE q.case_id = p.case_id AND q.status = 'pending' AND q.id > p.id);

CREATE UNIQUE INDEX one_pending_promise ON promise (case_id) WHERE status = 'pending';
