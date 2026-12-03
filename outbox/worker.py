"""Outbox worker: runs the side effects that calls queued (payment-link SMS, memory extraction).

Order per job: do the side effect, then mark the job done. A crash in between repeats the side effect
on the next run (at-least-once), so every side effect must be safe to repeat: the payment link is
created once per promise, so a repeated SMS carries the same link. The other order (mark, then send)
loses the SMS on a crash, which is worse.

Run:  uv run python -m outbox.worker
"""

import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

from loguru import logger

from outbox.providers import DuplicateReference

DEADLINE = timedelta(hours=72)  # retried this long, like Stripe's webhook retries (up to 3 days), then dead
LEASE = timedelta(minutes=5)     # a claimed job is someone's for this long; then a dead worker's job is taken back
BASE_DELAY_SECS = 30
MAX_DELAY_SECS = 3600
POLL_SECS = 2
PURGE_EVERY_SECS = 3600
CURRENCY = {"IN": "INR", "US": "USD"}


def retry_delay(tries):
    """Exponential backoff with full jitter: 0-30 s, 0-60 s, 0-120 s, ... capped at an hour.
    Jitter spreads retries out so a provider coming back from an outage isn't hit by all of them at once."""
    return timedelta(seconds=random.uniform(0, min(BASE_DELAY_SECS * 2 ** tries, MAX_DELAY_SECS)))


def claim(conn, now):
    """Takes the next due job, or one whose worker died (lease expired), and commits the claim. SKIP LOCKED:
    a second worker takes the next job instead of waiting for this one."""
    with conn.transaction():
        return conn.execute(
            "UPDATE outbox SET status = 'running', locked_until = %s, tries = tries + 1 WHERE id = ("
            "  SELECT id FROM outbox WHERE (status = 'pending' AND next_try_at <= %s)"
            "     OR (status = 'running' AND locked_until < %s)"
            "  ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) "
            "RETURNING id, idempotency_key, kind, payload, tries, created_at", (now + LEASE, now, now)).fetchone()


def run_once(conn, handlers, now=None):
    """Runs every job that is due. Returns how many ran. conn must be in autocommit mode (db.migrate.connect).

    Per job: claim and commit; run the handler and mark the job done in one transaction (a handler's own
    database writes commit with "done", so they happen once); on failure, back off and retry until the job is
    DEADLINE old, then mark it dead and alert. A provider outage of hours loses nothing."""
    now = now or datetime.now(timezone.utc)
    ran = 0
    while job := claim(conn, now):
        job_id, key, kind, payload, tries, created_at = job
        try:
            with conn.transaction():
                handlers[kind](conn, payload)
                conn.execute("UPDATE outbox SET status = 'done', locked_until = NULL WHERE id = %s", (job_id,))
        except Exception as e:
            dead = now - created_at >= DEADLINE
            with conn.transaction():
                conn.execute("UPDATE outbox SET status = %s, next_try_at = %s, locked_until = NULL WHERE id = %s",
                             ("dead" if dead else "pending", now + retry_delay(tries), job_id))
            if dead:
                logger.error(f"ALERT outbox job {key} is dead after {tries} tries: {e}. Requeue: "
                             f"uv run python -m outbox.worker requeue {job_id}")
            else:
                logger.warning(f"outbox job {key} failed (try {tries}), retrying: {e}")
        ran += 1
    return ran


def requeue(conn, job_id):
    """Puts a dead job back in the queue, after the cause is fixed."""
    with conn.transaction():
        return conn.execute("UPDATE outbox SET status = 'pending', next_try_at = now() WHERE id = %s "
                            "AND status = 'dead'", (job_id,)).rowcount


def payment_link_sms(gateway, sms):
    """Handler for 'payment_link_sms' jobs: get the promise's link (created once) and text it.
    The link is for the first instalment; later instalments get theirs from the workflow (P7)."""

    def handle(conn, payload):
        promise_id = payload["promise_id"]
        status = conn.execute("SELECT status FROM promise WHERE id = %s", (promise_id,)).fetchone()[0]
        if status != "pending":  # replaced by a newer promise, or already paid: its link would be wrong
            logger.info(f"promise {promise_id} is {status}; its payment link SMS is skipped")
            return
        amount, jurisdiction, phone = conn.execute(
            "SELECT (p.instalments->0->>'amount')::numeric, b.jurisdiction, cp.phone "
            "FROM promise p JOIN collection_case c ON c.id = p.case_id JOIN loan l ON l.id = c.loan_id "
            "JOIN borrower b ON b.id = l.borrower_id "
            "JOIN contact_point cp ON cp.borrower_id = b.id AND cp.status = 'ok' "
            "WHERE p.id = %s ORDER BY cp.id LIMIT 1", (promise_id,)).fetchone()
        currency = CURRENCY[jurisdiction]
        reference = f"promise-{promise_id}"
        try:
            link = gateway.create_link(reference, float(amount), currency)
        except DuplicateReference:  # an earlier try created it; send the same link again
            link = gateway.get_link(reference)
        sms.send(phone, f"YK Finance: pay {currency} {amount:,.0f} here: {link['url']}")

    return handle


def escalation_sms(sms):
    """Handler for 'escalation_sms' jobs: a warm transfer nobody took. Text the borrower the reference and when
    the team will call back. No loan details in the SMS: the phone may not be only theirs."""

    def handle(conn, payload):
        from zoneinfo import ZoneInfo

        from compliance.escalation import TEAM_TZ

        escalation_id = payload["escalation_id"]
        due, phone = conn.execute(
            "SELECT e.due_at, cp.phone FROM escalation e JOIN attempt a ON a.id = e.attempt_id "
            "JOIN contact_point cp ON cp.borrower_id = a.borrower_id AND cp.status = 'ok' "
            "WHERE e.id = %s ORDER BY cp.id LIMIT 1", (escalation_id,)).fetchone()
        local = due.astimezone(ZoneInfo(TEAM_TZ))
        sms.send(phone, f"YK Finance: your reference is ESC-{escalation_id}. Our team will call you back by "
                        f"{local:%-I %p on %A %-d %B}.")

    return handle


def main():
    from openai import OpenAI

    from db.migrate import connect
    from compliance.audit import audit, audit_call
    from db.spool import replay
    from db.store import finish_record
    from memory.extract import extract_memory, propose
    from db.privacy import purge_transcripts
    from journey.telephony import delete_old_recordings
    from memory.facts import purge
    from outbox.providers import FakeGateway, FakeSMS

    client = OpenAI(timeout=30, max_retries=1)  # a failed try is retried by the outbox with backoff
    twilio = None
    if os.environ.get("TWILIO_ACCOUNT_SID"):
        from twilio.rest import Client
        twilio = Client(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])
    handlers = {"payment_link_sms": payment_link_sms(FakeGateway(), FakeSMS()),
                "extract_memory": extract_memory(lambda turns: propose(client, turns)),
                "audit_call": audit_call(lambda turns, call, at: audit(client, turns, call, at)),
                "escalation_sms": escalation_sms(FakeSMS())}
    last_purge = 0
    if sys.argv[1:2] == ["requeue"]:
        with connect() as conn:
            print(f"requeued {requeue(conn, int(sys.argv[2]))} job")
        return
    with connect() as conn:
        logger.info("outbox worker started")
        while True:
            run_once(conn, handlers)
            replay(lambda record: finish_record(conn, record))  # calls that ended while Postgres was down
            if time.monotonic() - last_purge > PURGE_EVERY_SECS:
                now = datetime.now(timezone.utc)
                with conn.transaction():
                    facts, transcripts = purge(conn, now), purge_transcripts(conn, now)
                recordings = delete_old_recordings(twilio, conn, now) if twilio else 0
                if facts or transcripts or recordings:
                    logger.info(f"retention: removed {facts} facts, {transcripts} transcripts, {recordings} recordings")
                last_purge = time.monotonic()
            time.sleep(POLL_SECS)


if __name__ == "__main__":
    main()
