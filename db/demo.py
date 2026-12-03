"""The demo borrower in Postgres, so test calls write real rows (attempt, promise, outbox)."""

from datetime import datetime, timezone

import psycopg
from psycopg.types.json import Jsonb
from loguru import logger

from db.migrate import pool
from db.identity import recent_failures, secret_hash
from db.privacy import redact
from db.spool import save_or_spool
from db.store import finish_record, open_escalation, save_promise, start_attempt
from memory.facts import load_facts

import os

DEMO_PHONE = "+910000000000"  # fake number, used unless MY_PHONE_NUMBER is set (real test calls)


def demo_case(conn, account):
    """Creates the demo borrower, loan and an open case if missing. Returns (case_id, borrower_id)."""
    with conn.transaction():
        borrower = conn.execute(
            "INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
            "VALUES ('DEMO', %s, %s, %s, %s, %s) ON CONFLICT (lms_id) DO UPDATE SET name = EXCLUDED.name, "
            "dob_hash = EXCLUDED.dob_hash, postal_code_hash = EXCLUDED.postal_code_hash RETURNING id",
            (account["borrower"], account["timezone"], account["jurisdiction"], secret_hash(account["dob"]),
             secret_hash(account["pincode"]))).fetchone()[0]
        loan = conn.execute(
            "INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (lms_id) DO UPDATE SET overdue_amount = EXCLUDED.overdue_amount RETURNING id",
            (account["loan_number"], borrower, account["emi"], account["overdue"], account["dpd"])).fetchone()[0]
        phone = os.environ.get("MY_PHONE_NUMBER", DEMO_PHONE)
        conn.execute("DELETE FROM contact_point WHERE borrower_id = %s AND phone <> %s", (borrower, phone))
        conn.execute("INSERT INTO contact_point (borrower_id, phone) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                     (borrower, phone))
        case = conn.execute("SELECT id FROM collection_case WHERE loan_id = %s AND closed_at IS NULL",
                            (loan,)).fetchone()
        if case is None:
            case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') "
                                "RETURNING id", (loan,)).fetchone()
    return case[0], borrower


class UnknownCall(Exception):
    """A media stream that doesn't match a call we placed: never talk on it."""


def save_versions(attempt_id, versions):
    """What handled the call (release, agent, model, prompt, rules, corpus), once the release is chosen."""
    with pool().connection() as conn:
        conn.execute("UPDATE attempt SET versions = %s WHERE id = %s", (Jsonb(versions), attempt_id))


def open_call(backend, direction="outbound", attempt_id=None, call_sid=None, versions=None):
    """Gives the call an attempt row and saves its promises to Postgres.
    attempt_id: the row a journey's dial already wrote (passed through Twilio); otherwise a new one is made.
    The agent's facts still come from the demo account: loading any borrower from the database comes later.
    Returns a function that writes the outcome at the end of the call, or None if Postgres is unreachable
    (the call then runs in memory; a real dial would not happen at all, D-003).
    Blocking: the voice bot runs this, the save and the close in a thread (asyncio.to_thread), never on its
    event loop, so a slow database can't freeze the audio of other calls. Migrations run once at startup."""
    try:
        with pool().connection() as conn:
            if attempt_id:
                attempt = int(attempt_id)
                # Only a call still being dialled, and only by the call Twilio placed for it: a replayed or
                # forged stream can't take over an attempt. Saving the SID also covers a crash before the dial did.
                with conn.transaction():
                    row = conn.execute(
                        "UPDATE attempt SET status = 'IN_CALL', provider_call_id = %s WHERE id = %s "
                        "AND status = 'DIALING' AND (provider_call_id IS NULL OR provider_call_id = %s) "
                        "RETURNING case_id, borrower_id", (call_sid, attempt, call_sid)).fetchone()
                if row is None:
                    raise UnknownCall(f"attempt {attempt} is not a call being dialled by {call_sid}")
                case, borrower = row
            else:
                case, borrower = demo_case(conn, backend.account)
                attempt = start_attempt(conn, case, borrower, direction)
            if versions:  # which agent, model, prompt, rules and policy corpus handled this call
                with conn.transaction():
                    conn.execute("UPDATE attempt SET versions = %s WHERE id = %s", (Jsonb(versions), attempt))
            # The identity check runs against the stored answers, and failures count across calls.
            dob_hash, postal_hash = conn.execute("SELECT dob_hash, postal_code_hash FROM borrower WHERE id = %s",
                                                 (borrower,)).fetchone()
            backend.identity = {"dob": dob_hash, "postal": postal_hash}
            backend.prior_failures = recent_failures(conn, borrower)
            # Read now, before anyone speaks; the model sees it only in the verify_identity result.
            backend.memory = load_facts(conn, borrower, datetime.now(timezone.utc), for_agent=True)
    except psycopg.OperationalError as e:
        logger.warning(f"Postgres unreachable, this call is not saved: {e}")
        return None

    def save(instalments, method):
        with pool().connection() as conn:
            return save_promise(conn, case, attempt, instalments, method)

    def close():
        """The end-of-call record. If Postgres is down it is retried, then kept on disk and written later
        (db/spool.py): losing it would lose a distress escalation, a stop request or a promise's outcome."""
        record = {"attempt_id": attempt, "outcome": backend.outcome, "callback_at": backend.callback_at,
                  "verified": backend.verified, "transcript": redact(backend.transcript(), backend.verified_at),
                  "stop_requested": "stop_contact" in backend.signals, "call_times": backend.call_times,
                  "verify_failures": backend.verify_attempts - int(backend.verified),
                  "retrievals": backend.retrievals, "verified_turn": backend.verified_at,
                  "escalations": backend.escalations, "turn_waits": backend.turn_waits}
        return save_or_spool(save_record, record)

    def save_record(record):
        with pool().connection() as conn:
            finish_record(conn, record)

    def save_escalation(entry):
        with pool().connection() as conn:
            return open_escalation(conn, attempt, entry["reason"], entry["summary"], entry.get("card"))

    backend.attempt_id, backend.case_id = attempt, case
    backend.save = save
    backend.save_versions = lambda v: save_versions(attempt, v)
    backend.save_escalation = save_escalation
    logger.info(f"call saved as attempt {attempt} on case {case}")
    return close
