"""Case journeys on Temporal's time-skipping test server and a real Postgres. Days pass in seconds."""

import asyncio
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from temporalio.testing import WorkflowEnvironment

from journey.activities import next_dial_time
from journey.phone import FakePhone
from journey.worker import workers
from journey.workflow import QUEUE, CaseWorkflow
from tests.integration.test_db import _test_database_url, conn, make_case  # noqa: F401


@pytest.fixture
def env():
    loop = asyncio.new_event_loop()
    environment = loop.run_until_complete(WorkflowEnvironment.start_time_skipping())
    yield loop, environment
    loop.run_until_complete(environment.shutdown())
    loop.close()


def new_case(conn, n=1):
    """n cases, each on its own borrower and loan, with a working phone number."""
    cases = []
    for i in range(n):
        b = conn.execute("INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
                         "VALUES (%s, 'Rahul Sharma', 'Asia/Kolkata', 'IN', 'h1', 'h2') RETURNING id",
                         (f"B{i}-{uuid.uuid4().hex[:6]}",)).fetchone()[0]
        loan = conn.execute("INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) "
                            "VALUES (%s, %s, 4500, 5000, 3) RETURNING id", (f"L{b}", b)).fetchone()[0]
        conn.execute("INSERT INTO contact_point (borrower_id, phone) VALUES (%s, '+919800000001')", (b,))
        cases.append(conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') "
                                  "RETURNING id", (loan,)).fetchone()[0])
    conn.commit()
    return cases


def run_journeys(env, phone, cases, dial_limit=5, before_result=None):
    loop, environment = env

    async def go():
        steps, dials = workers(environment.client, phone, _test_database_url(), dial_limit)
        async with steps, dials:
            handles = [await environment.client.start_workflow(CaseWorkflow.run, case, id=f"case-{case}",
                                                               task_queue=QUEUE) for case in cases]
            if before_result:
                await before_result(handles)
            return [await h.result() for h in handles]

    return loop.run_until_complete(go())


def case_row(conn, case):
    return conn.execute("SELECT state, closed_at IS NOT NULL FROM collection_case WHERE id = %s", (case,)).fetchone()


def test_kept_promise_cures_the_case(conn, env):
    [case] = new_case(conn)
    phone = FakePhone({case: [("PTP", True)]})
    assert run_journeys(env, phone, [case]) == ["CURED"]
    assert phone.calls[case] == 1
    assert conn.execute("SELECT status FROM promise").fetchone()[0] == "kept"
    assert case_row(conn, case) == ("CURED", True)


def test_broken_promise_is_followed_up(conn, env):
    [case] = new_case(conn)
    phone = FakePhone({case: ["PTP", ("PTP", True)]})   # breaks the first promise, keeps the second
    assert run_journeys(env, phone, [case]) == ["CURED"]
    assert phone.calls[case] == 2
    assert [r[0] for r in conn.execute("SELECT status FROM promise ORDER BY id")] == ["broken", "kept"]


def test_no_answer_retries_then_stop_contact_ends_the_journey(conn, env):
    [case] = new_case(conn)
    phone = FakePhone({case: ["NO_ANSWER", "NO_ANSWER", "STOP_CONTACT"]})
    assert run_journeys(env, phone, [case]) == ["STOP_CONTACT"]
    assert phone.calls[case] == 3
    assert case_row(conn, case) == ("DO_NOT_CONTACT", True)


def test_daily_limit_moves_the_fourth_call_to_the_next_day(conn, env):
    [case] = new_case(conn)
    phone = FakePhone({case: ["NO_ANSWER"] * 4 + ["STOP_CONTACT"]})
    run_journeys(env, phone, [case])
    india = ZoneInfo("Asia/Kolkata")
    started = [r[0].astimezone(india) for r in conn.execute("SELECT started_at FROM attempt ORDER BY id")]
    assert phone.calls[case] == 5
    assert max(Counter(s.date() for s in started).values()) <= 3          # the RBI-era client cap: 3 a day
    assert all(8 <= s.hour < 19 for s in started)                          # only inside the calling window


def test_a_retried_dial_does_not_call_twice(conn, env):
    """The call is placed, then the worker loses the result. Temporal retries the dial activity."""
    [case] = new_case(conn)
    phone = FakePhone({case: [("PTP", True)]}, crash_once=[case])
    assert run_journeys(env, phone, [case]) == ["CURED"]
    assert phone.calls[case] == 1                                    # one call, despite the retry
    assert conn.execute("SELECT count(*), max(outcome) FROM attempt").fetchone() == (1, "PTP")


def test_dials_never_exceed_the_limit(conn, env):
    cases = new_case(conn, 6)
    phone = FakePhone({c: ["STOP_CONTACT"] for c in cases}, call_secs=0.3)
    assert run_journeys(env, phone, cases, dial_limit=2) == ["STOP_CONTACT"] * 6
    assert phone.max_in_progress == 2


def test_payment_signal_ends_the_wait(conn, env):
    [case] = new_case(conn)
    phone = FakePhone({case: ["NO_ANSWER"] * 3})
    _, environment = env

    async def pay_after_first_call(handles):
        while phone.calls.get(case, 0) < 1:
            # Test-server time, so a run at night skips to the calling window instead of waiting for it.
            await environment.sleep(timedelta(minutes=10))
        await handles[0].signal(CaseWorkflow.payment_received)

    assert run_journeys(env, phone, [case], before_result=pay_after_first_call) == ["CURED"]
    assert phone.calls[case] == 1
    assert case_row(conn, case) == ("CURED", True)


def test_stop_contact_flag_means_no_call(conn, env):
    [case] = new_case(conn)
    borrower = conn.execute("SELECT l.borrower_id FROM collection_case c JOIN loan l ON l.id = c.loan_id "
                            "WHERE c.id = %s", (case,)).fetchone()[0]
    conn.execute("INSERT INTO compliance.contact_rule (borrower_id, kind, set_by) VALUES (%s, 'stop_contact', 'call')",
                 (borrower,))
    conn.commit()
    phone = FakePhone({case: []})
    [result] = run_journeys(env, phone, [case])
    assert result.startswith("stopped:") and "stop_contact" in result  # at night the closed window is listed too
    assert phone.calls == {}


INDIA = {"timezone": "Asia/Kolkata", "jurisdiction": "IN"}


def test_next_dial_time():
    late = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)    # 19:30 in India: window closed
    early = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)    # 06:30 in India
    assert next_dial_time(["outside_calling_window"], INDIA, late).isoformat() == "2026-12-01T08:00:00+05:30"
    assert next_dial_time(["outside_calling_window"], INDIA, early).isoformat() == "2026-11-30T08:00:00+05:30"
    assert next_dial_time(["daily_attempt_limit"], INDIA, early).isoformat() == "2026-12-01T08:00:00+05:30"
    assert next_dial_time(["stop_contact"], INDIA, early) is None
