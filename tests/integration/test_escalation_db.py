"""Escalations from a call against a real Postgres: saved to the team's queue, and they stop the journey."""

from db.store import finish_call, save_promise
from journey.activities import call_result
from tests.integration.test_db import conn, make_attempt, make_case  # noqa: F401

TRANSCRIPT = [{"speaker": "borrower", "text": "I lost my job last month."}]


def ended(conn, escalations, promise=False):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    if promise:
        save_promise(conn, case, attempt, [{"amount": 2000, "date": "2026-12-20"}], "link")
        conn.commit()
    conn.autocommit = True
    finish_call(conn, attempt, "PTP", None, True, TRANSCRIPT, escalations=escalations)
    conn.autocommit = False
    return attempt


def test_an_escalation_is_queued_for_its_team_with_a_deadline(conn):
    attempt = ended(conn, [{"reason": "hardship", "summary": "Lost job in November."}])
    reason, route, team, due, handled = conn.execute(
        "SELECT reason, route, team, due_at, handled_at FROM escalation WHERE attempt_id = %s",
        (attempt,)).fetchone()
    assert (reason, route, team, handled) == ("hardship", "warm", "assistance", None) and due is not None


def test_an_escalation_stops_the_journey_even_with_a_promise_and_a_ptp_outcome(conn):
    attempt = ended(conn, [{"reason": "dispute", "summary": "Says the bounce charge is wrong."}], promise=True)
    assert call_result(conn, attempt)["outcome"] == "DISPUTE"  # not PTP: the case goes to a person


def test_a_call_without_an_escalation_keeps_its_outcome(conn):
    attempt = ended(conn, [], promise=True)
    assert call_result(conn, attempt)["outcome"] == "PTP"


def test_an_escalation_already_written_during_the_call_is_not_written_twice(conn):
    from db.store import open_escalation

    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.autocommit = True
    written = open_escalation(conn, attempt, "distress", "Said they don't want to live.")
    finish_call(conn, attempt, "DISTRESS", None, True, TRANSCRIPT,
                escalations=[{"reason": "distress", "summary": "x", "id": written},
                             {"reason": "other", "summary": "not saved during the call"}])
    conn.autocommit = False
    reasons = [r for r, in conn.execute("SELECT reason FROM escalation WHERE attempt_id = %s ORDER BY id",
                                        (attempt,))]
    assert reasons == ["distress", "other"]
