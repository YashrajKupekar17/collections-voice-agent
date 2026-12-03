"""The warm-transfer webhooks against a real Postgres: whisper, accept, and the fallback when nobody takes it."""

import pytest
from fastapi.testclient import TestClient
from psycopg_pool import ConnectionPool

from db.store import open_escalation
from outbox import worker
from outbox.providers import FakeSMS
from tests.integration.test_db import _test_database_url, conn, make_attempt, make_case  # noqa: F401
from voice import handoff

CARD = {"reason": "human_requested", "verified": True, "account": {"overdue": 5000, "currency": "INR", "dpd": 3},
        "borrower_said": ["Can I talk to a real person?"], "promises": [], "refused": [], "flags": [],
        "ai_summary": "Wants a person about the bounce charge."}


@pytest.fixture
def app(conn, monkeypatch):
    test_pool = ConnectionPool(_test_database_url(), open=True, min_size=1, max_size=2, kwargs={"autocommit": True})
    monkeypatch.setattr("db.migrate.pool", lambda: test_pool)
    monkeypatch.setenv("TWILIO_VALIDATE", "off")
    monkeypatch.setenv("HANDOFF_BASE_URL", "https://h.example")
    yield TestClient(handoff.app)
    test_pool.close()


def escalation(conn):
    b, _, case = make_case(conn)
    attempt = make_attempt(conn, b, case)
    conn.execute("INSERT INTO contact_point (borrower_id, phone, status) VALUES (%s, '+919811111111', 'ok') "
                 "ON CONFLICT DO NOTHING", (b,))
    eid = open_escalation(conn, attempt, "human_requested", CARD["ai_summary"], CARD)
    conn.commit()
    return eid


def test_the_colleague_hears_the_card_and_accepting_connects_the_call(app, conn):
    eid = escalation(conn)
    whisper = app.post(f"/handoff/whisper/{eid}").text
    assert "Can I talk to a real person?" in whisper and f"/handoff/accept/{eid}" in whisper
    assert app.post(f"/handoff/accept/{eid}").text == "<Response/>"
    assert app.post(f"/handoff/after/{eid}").text == "<Response/>"   # taken: nothing more to say
    assert conn.execute("SELECT transferred FROM escalation WHERE id = %s", (eid,)).fetchone()[0] is True


def test_nobody_takes_it_the_borrower_hears_when_we_will_call_and_gets_a_text(app, conn):
    eid = escalation(conn)
    after = app.post(f"/handoff/after/{eid}").text
    assert "Someone will call you back by" in after and after.endswith("<Hangup/></Response>")
    sms = FakeSMS()
    conn.autocommit = True
    worker.run_once(conn, {"escalation_sms": worker.escalation_sms(sms)})
    phone, text = sms.sent[0]
    assert phone == "+919811111111" and f"ESC-{eid}" in text and "5000" not in text  # no loan details by SMS


def test_requests_not_signed_by_twilio_are_refused(app, conn, monkeypatch):
    monkeypatch.setenv("TWILIO_VALIDATE", "on")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-token")
    assert app.post(f"/handoff/whisper/{escalation(conn)}").status_code == 403
