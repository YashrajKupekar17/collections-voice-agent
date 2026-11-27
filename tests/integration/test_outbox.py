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
    conn.rollback()  # the dead process's transaction never commits
    assert job_state(conn) == ("pending", 0)

    worker.run_once(conn, {"payment_link_sms": send}, NOW)  # the restarted worker
    assert len(sms.sent) == 2                       # at-least-once: Rahul got the SMS twice
    assert sms.sent[0][1] == sms.sent[1][1]         # ...with the same link
    assert len(gateway.links) == 1                  # one link exists, so he can't pay twice
    assert job_state(conn) == ("done", 1)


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


def test_job_is_dead_after_max_tries(conn):
    promise_with_sms_job(conn)
    handlers = {"payment_link_sms": worker.payment_link_sms(FakeGateway(), FakeSMS(fail_times=99))}
    for i in range(worker.MAX_TRIES):
        worker.run_once(conn, handlers, NOW + timedelta(days=i))
    assert job_state(conn) == ("dead", worker.MAX_TRIES)
