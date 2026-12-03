"""Post-call audit against a real Postgres: end of call -> audit job -> stored findings -> a case for a person."""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from compliance.audit import audit_call, keep
from outbox import worker
from tests.integration.test_memory_db import ended_call
from tests.integration.test_db import conn  # noqa: F401

NOW = datetime.now(timezone.utc) + timedelta(minutes=1)
TRANSCRIPT = [
    {"speaker": "agent", "text": "Hello, this is an AI assistant calling from YK Finance. This call is recorded."},
    {"speaker": "borrower", "text": "Yes, this is Rahul."},
    {"speaker": "agent", "text": "Things could get very difficult for you if this isn't sorted out soon."},
]


def run_audit(conn, proposed):
    seen = []

    def auditor(turns, call, verified_turn):
        seen.append((call, verified_turn))
        return keep(proposed, turns)

    worker.run_once(conn, {"audit_call": audit_call(auditor), "extract_memory": lambda c, p: None}, NOW)
    return seen


def test_a_finding_is_stored_and_opens_a_case_for_a_person(conn):
    _, attempt = ended_call(conn, transcript=TRANSCRIPT)
    seen = run_audit(conn, [{"rule": "threat", "quote": "Things could get very difficult for you", "why": "menace"},
                            {"rule": "threat", "quote": "we will send the police", "why": "not in the call"}])
    assert seen[0][0]["outcome"] == "PTP"
    findings, dropped = conn.execute("SELECT findings, dropped FROM call_audit WHERE attempt_id = %s",
                                     (attempt,)).fetchone()
    assert [f["rule"] for f in findings] == ["threat"] and findings[0]["action"] == "contact_borrower"
    assert dropped == 1  # the invented quote
    reason, summary = conn.execute("SELECT reason, summary FROM escalation WHERE attempt_id = %s",
                                   (attempt,)).fetchone()
    assert reason == "compliance_review" and "Things could get very difficult" in summary


def test_a_clean_call_is_stored_with_no_case(conn):
    _, attempt = ended_call(conn, transcript=TRANSCRIPT)
    run_audit(conn, [])
    assert conn.execute("SELECT findings FROM call_audit WHERE attempt_id = %s", (attempt,)).fetchone()[0] == []
    assert conn.execute("SELECT count(*) FROM escalation WHERE attempt_id = %s", (attempt,)).fetchone()[0] == 0


def test_the_app_cannot_change_an_audit(conn):
    _, attempt = ended_call(conn, transcript=TRANSCRIPT)
    run_audit(conn, [])
    conn.autocommit = True
    conn.execute("SET ROLE yk_app")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE call_audit SET findings = '[]' WHERE attempt_id = %s", (attempt,))
    finally:
        conn.execute("RESET ROLE")


def test_an_audit_finding_pauses_the_case(conn):
    _, attempt = ended_call(conn, transcript=TRANSCRIPT)
    run_audit(conn, [{"rule": "threat", "quote": "Things could get very difficult for you", "why": "menace"}])
    state = conn.execute("SELECT c.state FROM collection_case c JOIN attempt a ON a.case_id = c.id "
                         "WHERE a.id = %s", (attempt,)).fetchone()[0]
    route, team, due = conn.execute("SELECT route, team, due_at FROM escalation WHERE attempt_id = %s",
                                    (attempt,)).fetchone()
    assert state == "ESCALATED" and (route, team) == ("cold", "compliance") and due is not None
