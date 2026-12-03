"""The SLO report against a real Postgres, with calls whose results we know."""

from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from db.store import open_escalation
from ops.slo import budget_left, report
from tests.integration.test_db import conn, make_attempt, make_case  # noqa: F401

NOW = datetime.now(timezone.utc)


def call(conn, outcome, waits, case=None):
    b, case = case
    attempt = make_attempt(conn, b, case)
    conn.execute("UPDATE attempt SET status = 'ENDED', outcome = %s, ended_at = now(), turn_waits = %s "
                 "WHERE id = %s", (outcome, Jsonb(waits), attempt))
    conn.commit()
    return attempt


def test_the_report_counts_slow_turns_failed_calls_and_late_escalations(conn):
    b, _, case = make_case(conn)
    c = (b, case)
    call(conn, "PTP", [2.1, 2.8, 3.6], c)            # one slow turn
    call(conn, "SYSTEM_FAILURE", [2.0], c)           # failed
    call(conn, "REFUSED", [2.2, 12.5], c)            # a 12 s silence: counts as a failed call
    call(conn, "NO_ANSWER", [], c)                   # not answered: not in the call SLI
    late = call(conn, "HARDSHIP", [2.5], c)
    escalation = open_escalation(conn, late, "hardship", "Lost job.", now=NOW - timedelta(days=5))
    conn.execute("UPDATE escalation SET handled_at = due_at + interval '1 hour' WHERE id = %s", (escalation,))
    conn.commit()

    rows, _, open_overdue = report(conn, now=NOW)
    sli = {name: (good, total) for name, good, total, _ in rows}
    assert sli["turns answered within 3.0 s"] == (5, 7)
    assert sli["answered calls that worked"] == (2, 4)
    assert sli["escalations handled by deadline"] == (0, 1) and open_overdue == 0


def test_error_budget():
    assert abs(budget_left(bad=5, total=1000, target=0.99) - 0.5) < 1e-9  # half the 10 allowed failures used
    assert budget_left(bad=0, total=0, target=0.99) is None


def test_the_report_can_be_split_by_release(conn):
    b, _, case = make_case(conn)
    for outcome, release in [("PTP", "aaa"), ("SYSTEM_FAILURE", "bbb"), ("PTP", "bbb")]:
        attempt = call(conn, outcome, [2.0], (b, case))
        conn.execute("UPDATE attempt SET versions = %s WHERE id = %s", (Jsonb({"release": release}), attempt))
    conn.commit()
    from ops.slo import calls

    since = NOW - timedelta(days=1)
    assert calls(conn, since, "aaa") == (1, 1) and calls(conn, since, "bbb") == (1, 2)
    assert calls(conn, since) == (2, 3)
