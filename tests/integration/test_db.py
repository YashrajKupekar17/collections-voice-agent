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


def test_a_stream_joins_only_the_call_being_dialled(conn, monkeypatch):
    from db import demo
    from evals.backend import Backend

    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.execute("UPDATE attempt SET provider_call_id = 'CA1' WHERE id = %s", (attempt,))
    conn.commit()
    from psycopg_pool import ConnectionPool

    test_pool = ConnectionPool(_test_database_url(), open=True, min_size=1, max_size=2, kwargs={"autocommit": True})
    monkeypatch.setattr(demo, "pool", lambda: test_pool)
    backend = Backend({"borrower": "Rahul"})
    with pytest.raises(demo.UnknownCall):
        demo.open_call(backend, attempt_id=str(attempt), call_sid="CA-forged")
    close = demo.open_call(backend, attempt_id=str(attempt), call_sid="CA1")
    assert close is not None
    with pytest.raises(demo.UnknownCall):  # a replay of the same stream once the call is under way
        demo.open_call(backend, attempt_id=str(attempt), call_sid="CA1")
    close()
    test_pool.close()


def test_the_same_promise_written_differently_is_one_promise(conn):
    from db.store import promise_key

    assert promise_key(1, [{"amount": 2500, "date": "2026-12-01"}], "link") == \
        promise_key(1, [{"amount": 2500.0, "date": "2026-12-01"}], "link")
    assert promise_key(1, [{"amount": 2500, "date": "2026-12-01"}], "link") != \
        promise_key(1, [{"amount": 2500, "date": "2026-12-02"}], "link")


def test_a_closed_case_is_never_reopened(conn):
    from db.store import BadTransition, save_promise

    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.execute("UPDATE collection_case SET state = 'CURED', closed_at = now() WHERE id = %s", (case,))
    conn.commit()
    conn.autocommit = True
    with pytest.raises(BadTransition):  # a promise saved after the borrower paid in full
        save_promise(conn, case, attempt, INSTALMENTS, "link")
    assert conn.execute("SELECT count(*) FROM promise").fetchone()[0] == 0


def test_the_database_allows_one_pending_promise_per_case(conn):
    b, _, case = make_case(conn)
    insert = ("INSERT INTO promise (case_id, idempotency_key, instalments, method) "
              "VALUES (%s, %s, '[]', 'link')")
    conn.execute(insert, (case, "k1"))
    conn.commit()
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, (case, "k2"))
    conn.rollback()


def test_the_app_cannot_change_or_empty_the_audit_trail(conn):
    _, _, case = make_case(conn)
    conn.execute("INSERT INTO case_event (case_id, to_state, event) VALUES (%s, 'CONTACTING', 'opened')", (case,))
    conn.commit()
    conn.execute("SET ROLE yk_app")
    conn.execute("INSERT INTO case_event (case_id, to_state, event) VALUES (%s, 'PROMISED', 'promise')", (case,))
    for statement in ("DELETE FROM case_event", "UPDATE case_event SET event = 'x'", "TRUNCATE case_event",
                      "DELETE FROM compliance.contact_rule"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement)
        conn.rollback()
        conn.execute("SET ROLE yk_app")
    conn.execute("RESET ROLE")
    with pytest.raises(psycopg.errors.RaiseException):  # not even the owner can empty it
        conn.execute("TRUNCATE case_event")
    conn.rollback()
