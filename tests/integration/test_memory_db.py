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


def make_case_for(conn):
    """A second borrower: make_case always creates lms_id B1."""
    b = conn.execute("INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
                     "VALUES ('B2', 'Asha Rao', 'Asia/Kolkata', 'IN', 'h1', 'h2') RETURNING id").fetchone()[0]
    loan = conn.execute("INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) "
                        "VALUES ('L2', %s, 4500, 5000, 3) RETURNING id", (b,)).fetchone()[0]
    case = conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') RETURNING id",
                        (loan,)).fetchone()[0]
    conn.commit()
    return b, loan, case


def ended_call(conn, verified=True, outcome="PTP", transcript=TRANSCRIPT, call_times=()):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.autocommit = True
    finish_call(conn, attempt, outcome, None, verified, transcript, call_times=call_times)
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


def test_the_dial_check_obeys_hours_the_borrower_confirmed(conn):
    b, _ = ended_call(conn, call_times=[{"from": "08:00", "to": "18:00"}])  # read back and confirmed in the call
    loan = {"jurisdiction": "IN", "timezone": "Asia/Kolkata", "case_state": "CONTACTING"}
    eleven_am = datetime(2026, 12, 1, 11, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert "borrower_avoid_time" in check_dial(loan, [], contact_rules(conn, b), eleven_am)
    assert "borrower_avoid_time" not in check_dial(loan, [], contact_rules(conn, b), eleven_am.replace(hour=18))


def test_an_extracted_reading_alone_makes_no_rule(conn):
    b, _ = ended_call(conn)
    run_jobs(conn)  # the extractor read "don't call before 6": a fact for the next call to confirm, not a rule
    assert [f["field"] for f in load_facts(conn, b, NOW, for_agent=True)] == ["avoid_time", "salary_day"]
    assert contact_rules(conn, b) == []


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
    b, _ = ended_call(conn, call_times=[{"from": "08:00", "to": "18:00"}])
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


def test_stop_calling_heard_by_code_wins_over_the_models_outcome(conn):
    b, _ = ended_call(conn, outcome="REFUSED")
    assert contact_rules(conn, b) == []
    b2, _, case = make_case_for(conn)
    attempt = make_attempt(conn, b2, case)
    conn.autocommit = True
    finish_call(conn, attempt, "REFUSED", None, True, TRANSCRIPT, stop_requested=True)
    conn.autocommit = False
    assert {"kind": "stop_contact", "value": {}} in contact_rules(conn, b2)


def test_transcripts_expire_and_erasure_removes_them(conn):
    from db.privacy import forget_borrower, purge_transcripts

    b, attempt = ended_call(conn)
    conn.execute("UPDATE attempt SET provider_call_id = 'CA7', recording_key = 'twilio:CA7' WHERE id = %s", (attempt,))
    conn.commit()
    assert purge_transcripts(conn, NOW) == 0
    assert purge_transcripts(conn, NOW + timedelta(days=181)) == 1
    conn.execute("UPDATE attempt SET transcript = '[]' WHERE id = %s", (attempt,))
    assert forget_borrower(conn, b) == ["CA7"]  # the caller deletes these recordings at Twilio
    assert conn.execute("SELECT transcript FROM attempt WHERE id = %s", (attempt,)).fetchone()[0] is None


def test_the_outcome_is_written_once(conn):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.autocommit = True
    from db.store import finish_attempt
    finish_attempt(conn, attempt, "DROPPED")  # the dial gave up waiting for the bot
    finish_call(conn, attempt, "PTP", None, True, TRANSCRIPT)  # the bot reports late
    conn.autocommit = False
    outcome, transcript = conn.execute("SELECT outcome, transcript FROM attempt WHERE id = %s", (attempt,)).fetchone()
    assert outcome == "DROPPED" and transcript == TRANSCRIPT


def test_a_changed_call_time_keeps_the_old_rule_on_record(conn):
    b, _ = ended_call(conn, call_times=[{"from": "08:00", "to": "18:00"}])
    attempt = make_attempt(conn, b, conn.execute("SELECT id FROM collection_case").fetchone()[0])
    conn.autocommit = True
    finish_call(conn, attempt, "PTP", None, True, [], call_times=[{"from": "08:00", "to": "17:00"}])
    conn.autocommit = False
    rows = conn.execute("SELECT value->>'to', superseded_at IS NOT NULL FROM compliance.contact_rule "
                        "WHERE kind = 'avoid_time' ORDER BY id").fetchall()
    assert rows == [("18:00", True), ("17:00", False)]
    assert [r["value"]["to"] for r in contact_rules(conn, b) if r["kind"] == "avoid_time"] == ["17:00"]
