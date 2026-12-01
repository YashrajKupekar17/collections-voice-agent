"""The real-call dial's waiting logic, with a stand-in for Twilio's API and a real Postgres."""

import psycopg
import pytest

from db.store import finish_attempt
from journey import telephony
from tests.integration.test_db import _test_database_url, conn, make_case  # noqa: F401


class FakeCalls:
    """Twilio's client.calls: calls.create(...) places a call; calls(sid).fetch().status reads it.
    Statuses come from a list, one per fetch (the last one repeats)."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.created = []

    def __call__(self, sid):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return type("Call", (), {"fetch": lambda _: type("C", (), {"status": status})()})()

    def create(self, **kwargs):
        self.created.append(kwargs)
        return type("Call", (), {"sid": f"CA{len(self.created)}"})()


def phone_with(statuses):
    phone = telephony.TwilioPhone.__new__(telephony.TwilioPhone)  # skip __init__: no real Twilio client
    phone.host, phone.from_number = "example.ngrok.app", "+15550000000"
    phone.client = type("Client", (), {"calls": FakeCalls(statuses)})()
    return phone


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(telephony, "POLL_SECS", 0)
    monkeypatch.setattr(telephony, "STATUS_EVERY", 1)
    monkeypatch.setattr(telephony, "BOT_GRACE_SECS", 0)


def attempt_on_a_case(conn):
    b, _, case = make_case(conn)
    conn.execute("INSERT INTO contact_point (borrower_id, phone) VALUES (%s, '+919800000001')", (b,))
    attempt = conn.execute("INSERT INTO attempt (case_id, borrower_id, direction) VALUES (%s, %s, 'outbound') "
                           "RETURNING id", (case, b)).fetchone()[0]
    conn.commit()
    return case, attempt


def app_conn():
    return psycopg.connect(_test_database_url(), autocommit=True)


def test_the_call_carries_the_attempt_id_and_waits_for_the_bot(conn, fast):
    case, attempt = attempt_on_a_case(conn)
    phone = phone_with(["in-progress"])
    with app_conn() as c:
        beats = []

        def heartbeat():  # the voice bot finishes the call while the dial waits
            beats.append(1)
            if len(beats) == 3:
                finish_attempt(c, attempt, "PTP")

        phone.dial(c, attempt, case, None, heartbeat)
    sent = phone.client.calls.created[0]
    assert sent["to"] == "+919800000001" and f'name="attempt_id" value="{attempt}"' in sent["twiml"]
    assert conn.execute("SELECT outcome, provider_call_id FROM attempt").fetchone() == ("PTP", "CA1")


def test_busy_is_recorded_when_the_call_never_connects(conn, fast):
    case, attempt = attempt_on_a_case(conn)
    with app_conn() as c:
        phone_with(["ringing", "busy"]).dial(c, attempt, case, None)
    assert conn.execute("SELECT status, outcome FROM attempt").fetchone() == ("ENDED", "BUSY")


def test_a_call_that_completes_without_the_bot_is_dropped(conn, fast):
    case, attempt = attempt_on_a_case(conn)
    with app_conn() as c:
        phone_with(["completed"]).dial(c, attempt, case, None)
    assert conn.execute("SELECT outcome FROM attempt").fetchone()[0] == "DROPPED"


def test_a_retried_dial_follows_the_placed_call_instead_of_dialing(conn, fast):
    case, attempt = attempt_on_a_case(conn)
    conn.execute("UPDATE attempt SET provider_call_id = 'CA9' WHERE id = %s", (attempt,))
    conn.commit()
    phone = phone_with(["no-answer"])
    with app_conn() as c:
        assert phone.lookup(c, attempt) == "NO_ANSWER"
    assert phone.client.calls.created == []                     # nothing was dialed


def test_the_bot_outcome_is_never_overwritten(conn):
    _, attempt = attempt_on_a_case(conn)
    with app_conn() as c:
        finish_attempt(c, attempt, "PTP")
        finish_attempt(c, attempt, "DROPPED", only_if_open=True)
    assert conn.execute("SELECT outcome FROM attempt").fetchone()[0] == "PTP"


def test_calls_are_recorded_with_a_time_limit(conn, fast):
    case, attempt = attempt_on_a_case(conn)
    phone = phone_with(["busy"])
    with app_conn() as c:
        phone.dial(c, attempt, case, None)
    sent = phone.client.calls.created[0]
    assert sent["record"] is True and sent["recording_channels"] == "dual"
    assert sent["time_limit"] < 15 * 60  # Twilio ends the call before the dial activity's own limit
    assert conn.execute("SELECT recording_key FROM attempt WHERE id = %s", (attempt,)).fetchone()[0] == "twilio:CA1"


def test_old_recordings_are_deleted(conn):
    from datetime import datetime, timedelta, timezone

    case, attempt = attempt_on_a_case(conn)
    conn.execute("UPDATE attempt SET provider_call_id = 'CA9', recording_key = 'twilio:CA9', "
                 "started_at = now() - interval '200 days' WHERE id = %s", (attempt,))
    conn.commit()
    deleted = []
    recording = type("Rec", (), {"delete": lambda self: deleted.append(self)})()
    client = type("Client", (), {"recordings": type("R", (), {"list": lambda self, call_sid: [recording]})()})()
    with app_conn() as c:
        assert telephony.delete_old_recordings(client, c, datetime.now(timezone.utc)) == 1
        assert telephony.delete_old_recordings(client, c, datetime.now(timezone.utc)) == 0
    assert len(deleted) == 1
    assert conn.execute("SELECT recording_key FROM attempt").fetchone()[0] is None
