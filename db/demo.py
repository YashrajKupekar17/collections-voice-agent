"""The demo borrower in Postgres, so test calls write real rows (attempt, promise, outbox)."""

import hashlib
from datetime import datetime, timezone

import psycopg
from loguru import logger

from db.migrate import connect, migrate
from db.store import finish_call, save_promise, start_attempt
from memory.facts import load_facts

import os

DEMO_PHONE = "+910000000000"  # fake number, used unless MY_PHONE_NUMBER is set (real test calls)


def sha(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def demo_case(conn, account):
    """Creates the demo borrower, loan and an open case if missing. Returns (case_id, borrower_id)."""
    with conn.transaction():
        borrower = conn.execute(
            "INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
            "VALUES ('DEMO', %s, %s, %s, %s, %s) ON CONFLICT (lms_id) DO UPDATE SET name = EXCLUDED.name "
            "RETURNING id",
            (account["borrower"], account["timezone"], account["jurisdiction"], sha(account["dob"]),
             sha(account["pincode"]))).fetchone()[0]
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


def open_call(backend, direction="outbound", attempt_id=None):
    """Gives the call an attempt row and saves its promises to Postgres.
    attempt_id: the row a journey's dial already wrote (passed through Twilio); otherwise a new one is made.
    The agent's facts still come from the demo account: loading any borrower from the database comes later.
    Returns a function that writes the outcome at the end of the call, or None if Postgres is unreachable
    (the call then runs in memory; a real dial would not happen at all, D-003)."""
    try:
        # The voice bot calls Postgres from its event loop: timeouts keep a stall from freezing every call.
        conn = connect()
        migrate(conn)
        if attempt_id:
            attempt = int(attempt_id)
            with conn.transaction():
                case, borrower = conn.execute("UPDATE attempt SET status = 'IN_CALL' WHERE id = %s "
                                              "RETURNING case_id, borrower_id", (attempt,)).fetchone()
        else:
            case, borrower = demo_case(conn, backend.account)
            attempt = start_attempt(conn, case, borrower, direction)
        # Read now, before anyone speaks; the model sees it only in the verify_identity result.
        backend.memory = load_facts(conn, borrower, datetime.now(timezone.utc), for_agent=True)
    except psycopg.OperationalError as e:
        logger.warning(f"Postgres unreachable, this call is not saved: {e}")
        return None
    backend.save = lambda instalments, method: save_promise(conn, case, attempt, instalments, method)
    logger.info(f"call saved as attempt {attempt} on case {case}")

    def close():
        try:
            finish_call(conn, attempt, backend.outcome, backend.callback_at, backend.verified, backend.transcript())
        finally:
            conn.close()

    return close
