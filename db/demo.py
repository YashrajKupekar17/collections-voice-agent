"""The demo borrower in Postgres, so test calls write real rows (attempt, promise, outbox)."""

import hashlib

import psycopg
from loguru import logger

from db.migrate import database_url, migrate
from db.store import finish_attempt, save_promise, start_attempt

DEMO_PHONE = "+910000000000"  # fake number: the outbox's SMS provider is a stand-in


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
        conn.execute("INSERT INTO contact_point (borrower_id, phone) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                     (borrower, DEMO_PHONE))
        case = conn.execute("SELECT id FROM collection_case WHERE loan_id = %s AND closed_at IS NULL",
                            (loan,)).fetchone()
        if case is None:
            case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') "
                                "RETURNING id", (loan,)).fetchone()
    return case[0], borrower


def open_call(backend, direction="outbound"):
    """Gives the call an attempt row and saves its promises to Postgres.
    Returns a function that writes the outcome at the end of the call, or None if Postgres is unreachable
    (the call then runs in memory; a real dial would not happen at all, D-003)."""
    try:
        # autocommit: each `with conn.transaction()` in db.store is a real transaction, never a savepoint inside
        # one left open. Timeouts: the voice bot calls Postgres from its event loop, so a lock wait or a slow
        # query must fail fast (and the promise is not confirmed) instead of freezing every call in the process.
        conn = psycopg.connect(database_url(), connect_timeout=2, autocommit=True,
                               options="-c statement_timeout=2000 -c lock_timeout=1000")
        migrate(conn)
        case, borrower = demo_case(conn, backend.account)
        attempt = start_attempt(conn, case, borrower, direction)
    except psycopg.OperationalError as e:
        logger.warning(f"Postgres unreachable, this call is not saved: {e}")
        return None
    backend.save = lambda instalments, method: save_promise(conn, case, attempt, instalments, method)
    logger.info(f"call saved as attempt {attempt} on case {case}")

    def close():
        try:
            finish_attempt(conn, attempt, backend.outcome, backend.callback_at)
        finally:
            conn.close()

    return close
