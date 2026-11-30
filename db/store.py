"""Writes a call makes to Postgres. Each function is one transaction (on an autocommit connection)."""

import hashlib
import json

from psycopg.types.json import Jsonb


def promise_key(attempt_id, instalments, method):
    """Same promise in the same call -> same key. A retry, or the model calling create_promise twice,
    finds the first row instead of making a second one. A random UUID per call would not: each retry
    would bring a new UUID."""
    body = json.dumps({"attempt": attempt_id, "instalments": instalments, "method": method}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def save_promise(conn, case_id, attempt_id, instalments, method):
    """Saves a promise, queues its payment link and moves the case to PROMISED, all or nothing.

    Returns (promise_id, created). created is False when this promise was already saved;
    nothing else is written then, so no second SMS is queued.
    """
    key = promise_key(attempt_id, instalments, method)
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO promise (case_id, attempt_id, idempotency_key, instalments, method) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
            (case_id, attempt_id, key, Jsonb(instalments), method)).fetchone()
        if row is None:
            existing = conn.execute("SELECT id FROM promise WHERE idempotency_key = %s", (key,)).fetchone()
            return existing[0], False
        promise_id = row[0]
        conn.execute("UPDATE promise SET status = 'replaced' WHERE case_id = %s AND status = 'pending' AND id <> %s",
                     (case_id, promise_id))  # one live promise per case: the newest
        if method == "link":
            # The outbox row commits with the promise, so there is never a promise without its SMS
            # or an SMS for a promise that rolled back. A worker sends it after the call.
            conn.execute(
                "INSERT INTO outbox (idempotency_key, kind, payload) VALUES (%s, 'payment_link_sms', %s) "
                "ON CONFLICT (idempotency_key) DO NOTHING",
                (f"promise-{promise_id}-link", Jsonb({"promise_id": promise_id, "case_id": case_id})))
        move_case(conn, case_id, "PROMISED", "promise_created")
    return promise_id, True


def move_case(conn, case_id, to_state, event):
    """Changes the case state and logs the change. Runs inside the caller's transaction."""
    from_state = conn.execute("SELECT state FROM collection_case WHERE id = %s FOR UPDATE",
                              (case_id,)).fetchone()[0]
    conn.execute("UPDATE collection_case SET state = %s WHERE id = %s", (to_state, case_id))
    conn.execute("INSERT INTO case_event (case_id, from_state, to_state, event) VALUES (%s, %s, %s, %s)",
                 (case_id, from_state, to_state, event))


def start_attempt(conn, case_id, borrower_id, direction="outbound"):
    with conn.transaction():
        return conn.execute(
            "INSERT INTO attempt (case_id, borrower_id, direction, status) VALUES (%s, %s, %s, 'IN_CALL') "
            "RETURNING id", (case_id, borrower_id, direction)).fetchone()[0]


def finish_attempt(conn, attempt_id, outcome, callback_at=None, only_if_open=False):
    """Writes how the call ended. A call that ended without an outcome (the line dropped) is DROPPED.
    only_if_open: leave an outcome someone else (the voice bot) already wrote."""
    with conn.transaction():
        conn.execute("UPDATE attempt SET status = 'ENDED', outcome = %s, callback_at = %s, ended_at = now() "
                     "WHERE id = %s" + (" AND status <> 'ENDED'" if only_if_open else ""),
                     (outcome or "DROPPED", callback_at, attempt_id))


def finish_call(conn, attempt_id, outcome, callback_at, verified, transcript):
    """The voice bot's end of call, all or nothing: the outcome and transcript, the memory job for a
    verified call (memory/extract.py), and a stop-contact rule if the borrower asked us to stop calling.
    The rule is per borrower, so a new case on another loan doesn't call them again either."""
    with conn.transaction():
        borrower_id = conn.execute(
            "UPDATE attempt SET status = 'ENDED', outcome = %s, callback_at = %s, ended_at = now(), "
            "verified = %s, transcript = %s WHERE id = %s RETURNING borrower_id",
            (outcome or "DROPPED", callback_at, verified, Jsonb(transcript), attempt_id)).fetchone()[0]
        if verified and transcript:
            conn.execute("INSERT INTO outbox (idempotency_key, kind, payload) VALUES (%s, 'extract_memory', %s) "
                         "ON CONFLICT (idempotency_key) DO NOTHING",
                         (f"attempt-{attempt_id}-memory", Jsonb({"attempt_id": attempt_id})))
        if outcome == "STOP_CONTACT":
            conn.execute("INSERT INTO compliance.contact_rule (borrower_id, kind, set_by) "
                         "VALUES (%s, 'stop_contact', %s)", (borrower_id, f"call:{attempt_id}"))
