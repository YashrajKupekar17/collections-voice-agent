"""Integration tests against a real Postgres (docker compose up -d, or the CI service)."""

import json

import psycopg
import pytest

from db.migrate import database_url, migrate


def _test_database_url():
    """Tests drop and recreate everything, so they get their own database (yk_test), never the one calls write to."""
    url = database_url()
    base, name = url.rsplit("/", 1)
    with psycopg.connect(url, autocommit=True) as admin:
        if not admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (f"{name}_test",)).fetchone():
            admin.execute(f'CREATE DATABASE "{name}_test"')
    return f"{base}/{name}_test"


@pytest.fixture
def conn():
    with psycopg.connect(_test_database_url()) as c:
        c.execute("DROP SCHEMA IF EXISTS public CASCADE")
        c.execute("DROP SCHEMA IF EXISTS compliance CASCADE")
        c.execute("CREATE SCHEMA public")
        c.commit()
        migrate(c)
        yield c


def make_case(conn):
    b = conn.execute("INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
                     "VALUES ('B1', 'Rahul Sharma', 'Asia/Kolkata', 'IN', 'h1', 'h2') RETURNING id").fetchone()[0]
    loan = conn.execute("INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) "
                        "VALUES ('L1', %s, 4500, 5000, 3) RETURNING id", (b,)).fetchone()[0]
    case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') RETURNING id",
                        (loan,)).fetchone()[0]
    conn.commit()
    return b, loan, case


def test_migrate_is_idempotent(conn):
    assert migrate(conn) == []


def test_duplicate_promise_key_is_rejected(conn):
    _, _, case = make_case(conn)
    insert = ("INSERT INTO promise (case_id, idempotency_key, instalments, method) "
              "VALUES (%s, 'call-8812-promise', %s, 'link')")
    conn.execute(insert, (case, json.dumps([{"amount": 5000, "date": "2026-11-28"}])))
    conn.commit()
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, (case, json.dumps([{"amount": 5000, "date": "2026-11-28"}])))
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM promise").fetchone()[0] == 1


def test_redelivered_payment_is_ignored(conn):
    _, loan, _ = make_case(conn)
    insert = ("INSERT INTO payment (external_id, loan_id, amount, posted_at) "
              "VALUES ('UPI-123', %s, 5000, now()) ON CONFLICT (external_id) DO NOTHING")
    conn.execute(insert, (loan,))
    conn.execute(insert, (loan,))
    assert conn.execute("SELECT count(*) FROM payment").fetchone()[0] == 1


def test_only_one_open_case_per_loan(conn):
    _, loan, _ = make_case(conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'OPEN')", (loan,))
    conn.rollback()


def test_case_history_is_append_only(conn):
    _, _, case = make_case(conn)
    conn.execute("INSERT INTO case_event (case_id, from_state, to_state, event) "
                 "VALUES (%s, 'OPEN', 'CONTACTING', 'first_attempt')", (case,))
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE case_event SET to_state = 'CURED'")
    conn.rollback()


def test_attempts_are_counted_per_loan_across_cases(conn):
    from datetime import datetime, timezone

    from compliance.store import loan_attempts

    b, loan, case = make_case(conn)
    other_loan = conn.execute("INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) "
                              "VALUES ('L2', %s, 3000, 3000, 5) RETURNING id", (b,)).fetchone()[0]
    other_case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') "
                              "RETURNING id", (other_loan,)).fetchone()[0]
    conn.execute("UPDATE collection_case SET state = 'CURED', closed_at = now() WHERE id = %s", (case,))
    new_case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') "
                            "RETURNING id", (loan,)).fetchone()[0]
    for c in (case, new_case, other_case):
        conn.execute("INSERT INTO attempt (case_id, borrower_id, direction, outcome) "
                     "VALUES (%s, %s, 'outbound', 'NO_ANSWER')", (c, b))
    conn.commit()

    since = datetime(2000, 1, 1, tzinfo=timezone.utc)
    assert len(loan_attempts(conn, loan, since)) == 2   # both cases of this loan, not the other loan
    assert len(loan_attempts(conn, other_loan, since)) == 1


def test_decisions_are_logged_and_append_only(conn):
    from compliance.store import record_decision

    record_decision(conn, "output", {"text": "Your overdue is 5000"}, ["loan_detail_unverified"])
    conn.commit()
    row = conn.execute("SELECT point, allowed, reasons FROM compliance.decision").fetchone()
    assert row == ("output", False, ["loan_detail_unverified"])
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM compliance.decision")


from db.store import save_promise  # noqa: E402

INSTALMENTS = [{"amount": 5000, "date": "2026-11-28"}]


def make_attempt(conn, borrower, case):
    attempt = conn.execute("INSERT INTO attempt (case_id, borrower_id, direction) VALUES (%s, %s, 'outbound') "
                           "RETURNING id", (case, borrower)).fetchone()[0]
    conn.commit()
    return attempt


def test_saving_a_promise_twice_makes_one_promise_and_one_sms(conn):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    first = save_promise(conn, case, attempt, INSTALMENTS, "link")
    second = save_promise(conn, case, attempt, INSTALMENTS, "link")
    assert first[1] is True and second == (first[0], False)
    assert conn.execute("SELECT count(*) FROM promise").fetchone()[0] == 1
    assert conn.execute("SELECT kind, status FROM outbox").fetchall() == [("payment_link_sms", "pending")]
    assert conn.execute("SELECT state FROM collection_case WHERE id = %s", (case,)).fetchone()[0] == "PROMISED"
    assert conn.execute("SELECT count(*) FROM case_event").fetchone()[0] == 1


def test_a_failed_save_leaves_nothing_behind(conn):
    """A crash between the promise insert and the outbox insert must not leave a promise without its SMS."""
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.execute("ALTER TABLE outbox ADD CONSTRAINT fail_for_test CHECK (kind <> 'payment_link_sms')")
    conn.commit()
    with pytest.raises(psycopg.errors.CheckViolation):
        save_promise(conn, case, attempt, INSTALMENTS, "link")
    assert conn.execute("SELECT count(*) FROM promise").fetchone()[0] == 0
    assert conn.execute("SELECT state FROM collection_case WHERE id = %s", (case,)).fetchone()[0] == "CONTACTING"


def test_a_different_promise_in_the_same_call_is_a_new_row(conn):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    save_promise(conn, case, attempt, INSTALMENTS, "link")
    assert save_promise(conn, case, attempt, [{"amount": 5000, "date": "2026-11-29"}], "link")[1] is True


def test_a_call_writes_its_attempt_and_promise(conn):
    from db.demo import demo_case
    from db.store import finish_attempt, start_attempt
    from evals.backend import Backend

    account = {"borrower": "Rahul Sharma", "timezone": "Asia/Kolkata", "jurisdiction": "IN", "dob": "1992-05-05",
               "pincode": "411014", "loan_number": "YK2W118842", "emi": 4500, "overdue": 5000, "dpd": 3,
               "min_partial": 4500, "currency": "INR"}
    case, borrower = demo_case(conn, account)
    assert demo_case(conn, account) == (case, borrower)          # a second call reuses the open case
    attempt = start_attempt(conn, case, borrower)
    b = Backend(account, enforce=True, today=__import__("datetime").date(2026, 11, 25),
                save=lambda i, m: save_promise(conn, case, attempt, i, m))
    b.call("verify_identity", {"dob": "1992-05-05", "postal_code": "411014", "speaking_with_borrower": True})
    promise = {"instalments": INSTALMENTS, "method": "link"}
    b.call("create_promise", promise)
    b.hear("Yes.")
    assert b.call("create_promise", promise) == {"status": "recorded"}
    b.call("end_call", {"outcome": "PTP"})
    finish_attempt(conn, attempt, b.outcome)
    assert conn.execute("SELECT status, outcome FROM attempt").fetchone() == ("ENDED", "PTP")
    assert conn.execute("SELECT count(*) FROM promise WHERE attempt_id = %s", (attempt,)).fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
