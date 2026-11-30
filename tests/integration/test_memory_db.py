"""Memory against a real Postgres: end of call -> outbox job -> facts -> next call and the dial check."""

from datetime import datetime, timedelta, timezone

from compliance.dial import check_dial
from compliance.store import contact_rules
from db.store import finish_call
from memory.extract import extract_memory
from memory.facts import forget, load_facts, purge
from outbox import worker
from tests.integration.test_db import conn, make_attempt, make_case  # noqa: F401

NOW = datetime.now(timezone.utc) + timedelta(minutes=1)
TRANSCRIPT = [
    {"speaker": "agent", "text": "Hello, am I speaking with Rahul?"},
    {"speaker": "borrower", "text": "Yes. My salary comes on the 12th. Don't call me before 6, I'm at work."},
]
PROPOSED = [{"field": "salary_day", "value": "12", "quote": "My salary comes on the 12th"},
            {"field": "avoid_time", "value": "08:00-18:00", "quote": "Don't call me before 6"},
            {"field": "payment_method", "value": "branch", "quote": "I'll pay at the branch"}]  # never said


def ended_call(conn, verified=True, outcome="PTP", transcript=TRANSCRIPT):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.autocommit = True
    finish_call(conn, attempt, outcome, None, verified, transcript)
    conn.autocommit = False
    return b, attempt


def run_jobs(conn, proposed=PROPOSED):
    calls = []

    def proposer(turns):
        calls.append(turns)
        return proposed

    worker.run_once(conn, {"extract_memory": extract_memory(proposer)}, NOW)
    return calls


def test_verified_call_leaves_checked_facts_for_the_next_call(conn):
    b, _ = ended_call(conn)
    run_jobs(conn)
    facts = {f["field"]: f["value"] for f in load_facts(conn, b, NOW)}
    assert facts == {"salary_day": 12, "avoid_time": {"from": "08:00", "to": "18:00"}}  # branch: no quote


def test_the_dial_check_obeys_the_time_the_borrower_gave(conn):
    b, _ = ended_call(conn)
    run_jobs(conn)
    loan = {"jurisdiction": "IN", "timezone": "Asia/Kolkata", "case_state": "CONTACTING"}
    eleven_am = datetime(2026, 12, 1, 11, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert "borrower_avoid_time" in check_dial(loan, [], contact_rules(conn, b), eleven_am)
    assert "borrower_avoid_time" not in check_dial(loan, [], contact_rules(conn, b), eleven_am.replace(hour=18))


def test_unverified_call_queues_nothing(conn):
    ended_call(conn, verified=False)
    assert run_jobs(conn) == []
    assert conn.execute("SELECT count(*) FROM borrower_fact").fetchone()[0] == 0


def test_a_new_statement_supersedes_the_old_one(conn):
    b, _ = ended_call(conn)
    run_jobs(conn)
    attempt = make_attempt(conn, b, conn.execute("SELECT id FROM collection_case").fetchone()[0])
    conn.autocommit = True
    finish_call(conn, attempt, "PTP", None, True,
                [{"speaker": "borrower", "text": "New job, salary is on the 1st now."}])
    conn.autocommit = False
    run_jobs(conn, [{"field": "salary_day", "value": "1", "quote": "salary is on the 1st now"}])
    assert [f["value"] for f in load_facts(conn, b, NOW) if f["field"] == "salary_day"] == [1]
    history = conn.execute("SELECT value, superseded_at IS NOT NULL FROM borrower_fact "
                           "WHERE field = 'salary_day' ORDER BY id").fetchall()
    assert history == [(12, True), (1, False)]


def test_stop_calling_becomes_a_rule_for_every_loan(conn):
    b, _ = ended_call(conn, outcome="STOP_CONTACT")
    assert {"kind": "stop_contact", "value": {}} in contact_rules(conn, b)


def test_old_facts_are_purged_and_erasure_removes_the_rest(conn):
    b, _ = ended_call(conn)
    run_jobs(conn)
    later = NOW + timedelta(days=200)
    assert [f["field"] for f in load_facts(conn, b, later)] == ["avoid_time"]  # salary_day past 180 days
    assert purge(conn, later) == 1
    assert forget(conn, b) == 1
    assert load_facts(conn, b, NOW) == []
    assert contact_rules(conn, b)  # what the borrower asked us not to do is kept


def test_hidden_fields_never_reach_the_agent(conn):
    b, _ = ended_call(conn, transcript=[{"speaker": "borrower", "text": "I lost my job. Salary? None now."}])
    run_jobs(conn, [{"field": "delinquency_reason", "value": "unemployment", "quote": "I lost my job"}])
    assert [f["field"] for f in load_facts(conn, b, NOW)] == ["delinquency_reason"]
    assert load_facts(conn, b, NOW, for_agent=True) == []


def test_facts_of_a_field_removed_from_the_config_are_purged(conn):
    b, attempt = ended_call(conn)
    conn.execute("INSERT INTO borrower_fact (borrower_id, field, value, quote, attempt_id, said_at) "
                 "VALUES (%s, 'old_field', '1', 'x', %s, now())", (b, attempt))
    conn.commit()
    assert purge(conn, NOW) == 1
    assert load_facts(conn, b, NOW) == []
