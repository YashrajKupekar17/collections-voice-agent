"""Outbox worker: runs the side effects that calls queued (payment-link SMS, memory extraction).

Order per job: do the side effect, then mark the job done. A crash in between repeats the side effect
on the next run (at-least-once), so every side effect must be safe to repeat: the payment link is
created once per promise, so a repeated SMS carries the same link. The other order (mark, then send)
loses the SMS on a crash, which is worse.

Run:  uv run python -m outbox.worker
"""

import random
import time
from datetime import datetime, timedelta, timezone

from loguru import logger

from outbox.providers import DuplicateReference

MAX_TRIES = 5
BASE_DELAY_SECS = 30
MAX_DELAY_SECS = 3600
POLL_SECS = 2
PURGE_EVERY_SECS = 3600
CURRENCY = {"IN": "INR", "US": "USD"}


def retry_delay(tries):
    """Exponential backoff with full jitter: 0-30 s, 0-60 s, 0-120 s, ... capped at an hour.
    Jitter spreads retries out so a provider coming back from an outage isn't hit by all of them at once."""
    return timedelta(seconds=random.uniform(0, min(BASE_DELAY_SECS * 2 ** tries, MAX_DELAY_SECS)))


def run_once(conn, handlers, now=None):
    """Runs every job that is due, one transaction per job. Returns how many ran."""
    now = now or datetime.now(timezone.utc)
    ran = 0
    while True:
        with conn.transaction():
            # SKIP LOCKED: a second worker takes the next job instead of waiting for this one.
            job = conn.execute(
                "SELECT id, idempotency_key, kind, payload, tries FROM outbox "
                "WHERE status = 'pending' AND next_try_at <= %s ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
                (now,)).fetchone()
            if job is None:
                return ran
            job_id, key, kind, payload, tries = job
            try:
                with conn.transaction():  # savepoint: a failed handler query doesn't abort the job update
                    handlers[kind](conn, payload)
            except Exception as e:
                tries += 1
                dead = tries >= MAX_TRIES
                conn.execute("UPDATE outbox SET tries = %s, status = %s, next_try_at = %s WHERE id = %s",
                             (tries, "dead" if dead else "pending", now + retry_delay(tries), job_id))
                log = logger.error if dead else logger.warning
                log(f"outbox job {key} failed (try {tries}/{MAX_TRIES}): {e}")
            else:
                conn.execute("UPDATE outbox SET status = 'done', tries = tries + 1 WHERE id = %s", (job_id,))
            ran += 1


def payment_link_sms(gateway, sms):
    """Handler for 'payment_link_sms' jobs: get the promise's link (created once) and text it.
    The link is for the first instalment; later instalments get theirs from the workflow (P7)."""

    def handle(conn, payload):
        promise_id = payload["promise_id"]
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


def main():
    import psycopg
    from openai import OpenAI

    from db.migrate import database_url
    from memory.extract import extract_memory, propose
    from memory.facts import purge
    from outbox.providers import FakeGateway, FakeSMS

    client = OpenAI(timeout=30, max_retries=1)  # a failed try is retried by the outbox with backoff
    handlers = {"payment_link_sms": payment_link_sms(FakeGateway(), FakeSMS()),
                "extract_memory": extract_memory(lambda turns: propose(client, turns))}
    last_purge = 0
    with psycopg.connect(database_url()) as conn:
        logger.info("outbox worker started")
        while True:
            run_once(conn, handlers)
            if time.monotonic() - last_purge > PURGE_EVERY_SECS:
                with conn.transaction():
                    removed = purge(conn, datetime.now(timezone.utc))
                if removed:
                    logger.info(f"purged {removed} facts past retention")
                last_purge = time.monotonic()
            time.sleep(POLL_SECS)


if __name__ == "__main__":
    main()
