"""Outbox worker against a real Postgres: retries, dead jobs, and a crash between send and mark."""

from datetime import datetime, timedelta, timezone

import pytest

from db.store import save_promise
from outbox import worker
from outbox.providers import FakeGateway, FakeSMS
from tests.integration.test_db import INSTALMENTS, conn, make_attempt, make_case  # noqa: F401

NOW = datetime.now(timezone.utc) + timedelta(minutes=1)  # jobs are due from the moment they are queued


class Crash(BaseException):
    """Stands in for the process dying: not an Exception, so the worker can't catch it and nothing commits."""


def promise_with_sms_job(conn):
    b, _, case = make_case(conn)
    conn.execute("INSERT INTO contact_point (borrower_id, phone) VALUES (%s, '+919800000001')", (b,))
    conn.commit()
    conn.autocommit = True  # as the worker's connection is (db.migrate.connect)
    return save_promise(conn, case, make_attempt(conn, b, case), INSTALMENTS, "link")[0]


def job_state(conn):
    return conn.execute("SELECT status, tries FROM outbox").fetchone()


def test_sends_the_link_and_marks_the_job_done(conn):
    promise_with_sms_job(conn)
    gateway, sms = FakeGateway(), FakeSMS()
    assert worker.run_once(conn, {"payment_link_sms": worker.payment_link_sms(gateway, sms)}, NOW) == 1
    assert len(sms.sent) == 1 and "pay.example/l/1" in sms.sent[0][1] and "INR 5,000" in sms.sent[0][1]
    assert job_state(conn) == ("done", 1)
    assert worker.run_once(conn, {"payment_link_sms": worker.payment_link_sms(gateway, sms)}, NOW) == 0


def test_crash_after_sending_repeats_the_sms_with_the_same_link(conn):
    promise_with_sms_job(conn)
    gateway, sms = FakeGateway(), FakeSMS()
    send = worker.payment_link_sms(gateway, sms)

    def send_then_crash(conn, payload):
        send(conn, payload)
        raise Crash()  # the SMS is out; the worker dies before marking the job done

    with pytest.raises(Crash):
        worker.run_once(conn, {"payment_link_sms": send_then_crash}, NOW)
    assert job_state(conn) == ("running", 1)        # claimed, and its worker died
    assert worker.run_once(conn, {"payment_link_sms": send}, NOW) == 0  # still leased to the dead worker

    worker.run_once(conn, {"payment_link_sms": send}, NOW + worker.LEASE + timedelta(seconds=1))  # lease over
    assert len(sms.sent) == 2                       # at-least-once: Rahul got the SMS twice
    assert sms.sent[0][1] == sms.sent[1][1]         # ...with the same link
    assert len(gateway.links) == 1                  # one link exists, so he can't pay twice
    assert job_state(conn) == ("done", 2)


def test_provider_outage_is_retried_later_with_backoff(conn):
    promise_with_sms_job(conn)
    sms = FakeSMS(fail_times=1)
    handlers = {"payment_link_sms": worker.payment_link_sms(FakeGateway(), sms)}
    worker.run_once(conn, handlers, NOW)
    assert job_state(conn) == ("pending", 1) and sms.sent == []
    next_try = conn.execute("SELECT next_try_at FROM outbox").fetchone()[0]
    assert NOW <= next_try <= NOW + timedelta(seconds=60)
    assert worker.run_once(conn, handlers, NOW) == 0            # not due yet
    worker.run_once(conn, handlers, next_try)
    assert job_state(conn) == ("done", 2) and len(sms.sent) == 1


def test_a_job_is_retried_for_72_hours_then_dead_and_can_be_requeued(conn):
    promise_with_sms_job(conn)
    handlers = {"payment_link_sms": worker.payment_link_sms(FakeGateway(), FakeSMS(fail_times=99))}
    for hours in (0, 24, 48):  # an outage of two days loses nothing
        worker.run_once(conn, handlers, NOW + timedelta(hours=hours))
        assert job_state(conn)[0] == "pending"
    worker.run_once(conn, handlers, NOW + timedelta(hours=73))
    assert job_state(conn) == ("dead", 4)
    job_id = conn.execute("SELECT id FROM outbox").fetchone()[0]
    assert worker.requeue(conn, job_id) == 1 and job_state(conn)[0] == "pending"


def test_a_replaced_promise_gets_no_sms(conn):
    promise_with_sms_job(conn)
    conn.execute("UPDATE promise SET status = 'replaced'")
    sms = FakeSMS()
    worker.run_once(conn, {"payment_link_sms": worker.payment_link_sms(FakeGateway(), sms)}, NOW)
    assert sms.sent == [] and job_state(conn) == ("done", 1)
