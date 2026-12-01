"""Case journeys on Temporal's time-skipping test server and a real Postgres. Days pass in seconds."""

import asyncio
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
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
        steps, dials = workers(environment.client, phone, _test_database_url(), dial_limit, dial_cps=1000)
        async with steps, dials:
            handles = [await environment.client.start_workflow(CaseWorkflow.run, case, id=f"case-{case}",
                                                               task_queue=QUEUE) for case in cases]
            if before_result:
                await before_result(handles)
            # A failing workflow task retries forever instead of failing the run: bound the wait.
            return [await asyncio.wait_for(h.result(), 60) for h in handles]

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
    assert case_row(conn, case) == ("DO_NOT_CONTACT", True)  # no open case is left without a journey


INDIA = {"timezone": "Asia/Kolkata", "jurisdiction": "IN"}


def test_next_dial_time():
    late = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)    # 19:30 in India: window closed
    early = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)    # 06:30 in India
    ist = ZoneInfo("Asia/Kolkata")
    assert next_dial_time(["outside_calling_window"], INDIA, late) == datetime(2026, 12, 1, 8, 0, tzinfo=ist)
    assert next_dial_time(["outside_calling_window"], INDIA, early) == datetime(2026, 11, 30, 8, 0, tzinfo=ist)
    assert next_dial_time(["daily_attempt_limit"], INDIA, early) == datetime(2026, 12, 1, 8, 0, tzinfo=ist)
    assert next_dial_time(["stop_contact"], INDIA, early) is None


def run_dial_at(conn, phone, case, when):
    """Runs the dial activity as a worker would pick it up at `when` (Temporal server time)."""
    from dataclasses import replace

    from temporalio.testing import ActivityEnvironment

    from journey.activities import Activities

    env = ActivityEnvironment()
    env.info = replace(ActivityEnvironment.default_info(), started_time=when)
    return env.run(Activities(phone, _test_database_url()).dial, case, f"case-{case}-call-1", when.isoformat())


def test_dial_rechecks_the_window_when_it_actually_runs(conn):
    [case] = new_case(conn)
    phone = FakePhone({case: ["NO_ANSWER"]})
    gated_at = datetime(2026, 12, 1, 13, 25, tzinfo=timezone.utc)   # 18:55 IST: the gate allowed it
    picked_up = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)   # 19:30 IST: after a queue backlog
    result = run_dial_at(conn, phone, case, picked_up)
    assert result["broken"] == ["outside_calling_window"] and result["outcome"] is None
    assert phone.calls == {} and conn.execute("SELECT count(*) FROM attempt").fetchone()[0] == 0
    assert gated_at < picked_up


def test_india_calls_need_a_1600_caller_id(conn, monkeypatch):
    [case] = new_case(conn)
    noon = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)  # 12:00 IST
    us_number = FakePhone({case: ["NO_ANSWER"]}, from_number="+15550100000")
    assert run_dial_at(conn, us_number, case, noon)["broken"] == ["caller_id_not_allowed"]
    monkeypatch.setenv("TEST_NUMBERS", "+919800000001")  # our own phone, for demos
    assert run_dial_at(conn, us_number, case, noon)["outcome"] == "NO_ANSWER"
    dialed_at = conn.execute("SELECT dialed_at FROM attempt").fetchone()[0]
    assert dialed_at == noon


def test_a_journey_that_runs_out_of_dials_closes_its_case(conn, env):
    [case] = new_case(conn)
    phone = FakePhone({}, default="NO_ANSWER")
    assert run_journeys(env, phone, [case]) == ["rounds_exhausted"]
    assert phone.calls[case] == 12  # waits for the calling window and daily limits don't use up dials
    assert case_row(conn, case) == ("UNREACHABLE", True)


def test_each_instalment_is_checked_on_its_own_day(conn):
    from journey.activities import Activities

    [case] = new_case(conn)
    b = conn.execute("SELECT l.borrower_id, l.id FROM collection_case c JOIN loan l ON l.id = c.loan_id "
                     "WHERE c.id = %s", (case,)).fetchone()
    attempt = conn.execute("INSERT INTO attempt (case_id, borrower_id, direction) VALUES (%s, %s, 'outbound') "
                           "RETURNING id", (case, b[0])).fetchone()[0]
    conn.commit()
    from db.store import save_promise
    conn.autocommit = True
    promise, _ = save_promise(conn, case, attempt, [{"amount": 2500, "date": "2026-12-01"},
                                                    {"amount": 2500, "date": "2026-12-05"}], "link")
    conn.execute("INSERT INTO payment (external_id, loan_id, amount, posted_at) VALUES ('p1', %s, 2500, now())", (b[1],))
    conn.autocommit = False
    acts = Activities(None, _test_database_url())
    assert acts.check_promise(promise, 0) == "on_track"  # the first half came in
    assert acts.check_promise(promise, 1) == "broken"    # the second didn't
    assert case_row(conn, case) == ("CONTACTING", False)


def test_promises_are_checked_at_the_end_of_the_borrowers_day():
    from journey.activities import check_time

    assert check_time("2026-12-01", "America/New_York") == "2026-12-03T00:00:00-05:00"  # midnight + 1 day posting
    assert check_time("2026-12-01", "Asia/Kolkata") == "2026-12-03T00:00:00+05:30"


def test_reconcile_starts_orphaned_cases_once(conn, env):
    from journey.reconcile import reconcile

    loop, environment = env
    [case] = new_case(conn)  # a case whose journey never started
    phone = FakePhone({case: ["STOP_CONTACT"]})

    async def go():
        steps, dials = workers(environment.client, phone, _test_database_url(), 5, dial_cps=1000)
        async with steps, dials:
            first = await reconcile(environment.client, _test_database_url())
            second = await reconcile(environment.client, _test_database_url())  # running or done: not again
            await environment.sleep(timedelta(days=1))  # past any wait for the calling window
            result = await asyncio.wait_for(environment.client.get_workflow_handle(f"case-{case}").result(), 60)
            return first, second, result

    first, second, result = loop.run_until_complete(go())
    assert first == [case] and second == [] and result == "STOP_CONTACT"
    assert phone.calls[case] == 1


def test_each_call_is_linked_to_the_decision_that_allowed_it(conn, monkeypatch):
    [case] = new_case(conn)
    noon = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)
    result = run_dial_at(conn, FakePhone({case: ["NO_ANSWER"]}), case, noon)
    allowed, inputs = conn.execute("SELECT allowed, inputs FROM compliance.decision WHERE attempt_id = %s",
                                   (result["attempt_id"],)).fetchone()
    assert allowed and inputs["local_times"]["Asia/Kolkata"].startswith("2026-12-01T12:00")
    assert inputs["caller_id"] == "+911600000001" and "phone" not in inputs["loan"]


def us_case(conn):
    b = conn.execute("INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
                     "VALUES ('US1', 'Rahul Sharma', 'America/New_York', 'US', 'h1', 'h2') RETURNING id").fetchone()[0]
    loan = conn.execute("INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) "
                        "VALUES ('LUS1', %s, 450, 500, 3) RETURNING id", (b,)).fetchone()[0]
    conn.execute("INSERT INTO contact_point (borrower_id, phone, consent) VALUES (%s, '+12125550100', true)", (b,))
    case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') RETURNING id",
                        (loan,)).fetchone()[0]
    conn.commit()
    return b, case


def test_a_requested_callback_is_not_held_by_the_quiet_period(conn):
    from journey.activities import check_now

    b, case = us_case(conn)
    asked = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)  # 10 AM Eastern: "call me tomorrow at 11"
    conn.execute("INSERT INTO attempt (case_id, borrower_id, direction, status, outcome, callback_at, started_at, "
                 "ended_at) VALUES (%s, %s, 'outbound', 'ENDED', 'CALLBACK_REQUESTED', %s, %s, %s)",
                 (case, b, asked + timedelta(days=1, hours=1), asked, asked))
    conn.commit()
    _, before, _ = check_now(conn, case, asked + timedelta(hours=3))   # not their time yet: the quiet period holds
    _, at_time, inputs = check_now(conn, case, asked + timedelta(days=1, hours=1))
    assert "quiet_period_after_conversation" in before
    assert at_time == [] and inputs["callback_consented"]


def test_the_latest_consent_record_wins(conn):
    from journey.activities import case_facts

    b, case = us_case(conn)
    assert case_facts(conn, case)["consent"] is True  # from the loan agreement (contact_point)
    conn.execute("INSERT INTO compliance.consent (borrower_id, phone, channel, granted, source) "
                 "VALUES (%s, '+12125550100', 'voice', false, 'call:1')", (b,))
    conn.commit()
    assert case_facts(conn, case)["consent"] is False
    with pytest.raises(psycopg.errors.RaiseException):  # the record can't be rewritten
        conn.execute("UPDATE compliance.consent SET granted = true")
    conn.rollback()
