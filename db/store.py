"""Writes a call makes to Postgres. Each function is one transaction (on an autocommit connection)."""

import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal

from loguru import logger

from psycopg.types.json import Jsonb


def promise_key(attempt_id, instalments, method):
    """Same promise in the same call -> same key. A retry, or the model calling create_promise twice,
    finds the first row instead of making a second one. A random UUID per call would not: each retry
    would bring a new UUID. Amounts and dates are normalised first, so 2500 and 2500.0 are one promise."""
    canonical = [{"amount": f"{Decimal(str(i['amount'])).quantize(Decimal('0.01'))}",
                  "date": date.fromisoformat(str(i["date"])).isoformat()} for i in instalments]
    body = json.dumps({"attempt": attempt_id, "instalments": canonical, "method": method}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def save_promise(conn, case_id, attempt_id, instalments, method):
    """Saves a promise, queues its payment link and moves the case to PROMISED, all or nothing.

    Returns (promise_id, created). created is False when this promise was already saved;
    nothing else is written then, so no second SMS is queued.
    The case row is locked first: two saves on one case run one after the other, so the newest promise
    replaces the older one and only one stays pending (the one_pending_promise index backs this up).
    """
    key = promise_key(attempt_id, instalments, method)
    with conn.transaction():
        conn.execute("SELECT 1 FROM collection_case WHERE id = %s FOR UPDATE", (case_id,))
        existing = conn.execute("SELECT id FROM promise WHERE idempotency_key = %s", (key,)).fetchone()
        if existing:
            return existing[0], False
        conn.execute("UPDATE promise SET status = 'replaced' WHERE case_id = %s AND status = 'pending'",
                     (case_id,))  # one live promise per case: the newest
        promise_id = conn.execute(
            "INSERT INTO promise (case_id, attempt_id, idempotency_key, instalments, method) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (case_id, attempt_id, key, Jsonb(instalments), method)).fetchone()[0]
        if method == "link":
            # The outbox row commits with the promise, so there is never a promise without its SMS
            # or an SMS for a promise that rolled back. A worker sends it after the call.
            conn.execute(
                "INSERT INTO outbox (idempotency_key, kind, payload) VALUES (%s, 'payment_link_sms', %s) "
                "ON CONFLICT (idempotency_key) DO NOTHING",
                (f"promise-{promise_id}-link", Jsonb({"promise_id": promise_id, "case_id": case_id})))
        move_case(conn, case_id, "PROMISED", "promise_created")
    return promise_id, True


# Case states a case may move to from each state. Closed states (CURED, ROLLED, DO_NOT_CONTACT) go nowhere:
# a late write (a promise saved after the case was cured) fails instead of reopening it.
TRANSITIONS = {
    "OPEN": {"CONTACTING", "PROMISED", "UNREACHABLE", "ESCALATED", "DO_NOT_CONTACT", "CURED", "ROLLED"},
    "CONTACTING": {"PROMISED", "UNREACHABLE", "ESCALATED", "DO_NOT_CONTACT", "CURED", "ROLLED"},
    "PROMISED": {"PROMISED", "CONTACTING", "ESCALATED", "DO_NOT_CONTACT", "CURED", "ROLLED"},
    "UNREACHABLE": {"CONTACTING", "PROMISED", "ESCALATED", "DO_NOT_CONTACT", "CURED", "ROLLED"},
    "ESCALATED": {"CONTACTING", "PROMISED", "DO_NOT_CONTACT", "CURED", "ROLLED"},
    "CURED": set(), "ROLLED": set(), "DO_NOT_CONTACT": set(),
}


class BadTransition(Exception):
    pass


def move_case(conn, case_id, to_state, event):
    """Changes the case state and logs the change. Runs inside the caller's transaction."""
    from_state = conn.execute("SELECT state FROM collection_case WHERE id = %s FOR UPDATE",
                              (case_id,)).fetchone()[0]
    if to_state not in TRANSITIONS[from_state]:
        raise BadTransition(f"case {case_id}: {from_state} -> {to_state} ({event}) is not allowed")
    conn.execute("UPDATE collection_case SET state = %s WHERE id = %s", (to_state, case_id))
    conn.execute("INSERT INTO case_event (case_id, from_state, to_state, event) VALUES (%s, %s, %s, %s)",
                 (case_id, from_state, to_state, event))


def start_attempt(conn, case_id, borrower_id, direction="outbound"):
    with conn.transaction():
        return conn.execute(
            "INSERT INTO attempt (case_id, borrower_id, direction, status) VALUES (%s, %s, %s, 'IN_CALL') "
            "RETURNING id", (case_id, borrower_id, direction)).fetchone()[0]


def finish_attempt(conn, attempt_id, outcome, callback_at=None, only_if_open=False):
    """Writes how the call ended. A call that ended without an outcome (the line dropped) is DROPPED.
    only_if_open: leave an outcome someone else (the voice bot) already wrote."""
    with conn.transaction():
        conn.execute("UPDATE attempt SET status = 'ENDED', outcome = %s, callback_at = %s, ended_at = now() "
                     "WHERE id = %s" + (" AND status <> 'ENDED'" if only_if_open else ""),
                     (outcome or "DROPPED", callback_at, attempt_id))


def open_escalation(conn, attempt_id, reason, summary, card=None, transferred=False, now=None):
    """Adds an escalation to its team's queue with its route and deadline (compliance/escalation.py). Returns its id."""
    from compliance.escalation import due_at, route

    kind, team, days = route(reason)
    return conn.execute(
        "INSERT INTO escalation (case_id, attempt_id, reason, summary, route, team, due_at, card, transferred) "
        "SELECT case_id, id, %s, %s, %s, %s, %s, %s, %s FROM attempt WHERE id = %s RETURNING id",
        (reason, summary, kind, team, due_at(now or datetime.now(timezone.utc), days),
         Jsonb(card) if card else None, transferred, attempt_id)).fetchone()[0]


def finish_record(conn, record):
    """finish_call from a saved end-of-call record (db/demo.py, db/spool.py)."""
    r = dict(record)
    finish_call(conn, r.pop("attempt_id"), r.pop("outcome"), r.pop("callback_at"), r.pop("verified"),
                r.pop("transcript"), **r)


def finish_call(conn, attempt_id, outcome, callback_at, verified, transcript, stop_requested=False, call_times=(),
                verify_failures=0, retrievals=(), verified_turn=None, escalations=(), turn_waits=()):
    """The voice bot's end of call, all or nothing: the outcome and transcript (already redacted, db/privacy.py),
    the memory job for a verified call (memory/extract.py), and a stop-contact rule if the caller asked us to
    stop calling. stop_requested comes from code hearing it (compliance/input.py), so the rule doesn't depend
    on the outcome the model chose. The rule is per borrower: a new case on another loan doesn't call either."""
    with conn.transaction():
        # The outcome is written once. If the dial already gave up on the bot (DROPPED), its answer stands: the
        # journey acted on it. The transcript and the facts below are still kept.
        borrower_id, status = conn.execute("SELECT borrower_id, status FROM attempt WHERE id = %s FOR UPDATE",
                                           (attempt_id,)).fetchone()
        if status == "ENDED":
            logger.warning(f"attempt {attempt_id}: the bot's outcome {outcome} came after the dial closed the call")
            conn.execute("UPDATE attempt SET verified = %s, transcript = %s, verify_failures = %s WHERE id = %s",
                         (verified, Jsonb(transcript), verify_failures, attempt_id))
        else:
            conn.execute("UPDATE attempt SET status = 'ENDED', outcome = %s, callback_at = %s, ended_at = now(), "
                         "verified = %s, transcript = %s, verify_failures = %s WHERE id = %s",
                         (outcome or "DROPPED", callback_at, verified, Jsonb(transcript), verify_failures, attempt_id))
        conn.execute("UPDATE attempt SET retrievals = %s, verified_turn = %s, turn_waits = %s WHERE id = %s",
                     (Jsonb(list(retrievals)), verified_turn if verified else None, Jsonb(list(turn_waits)),
                      attempt_id))
        for e in escalations:  # a person's work queue; the journey pauses the case (journey/activities.py)
            if "id" not in e:  # not already written during the call (Backend.escalate)
                open_escalation(conn, attempt_id, e["reason"], e["summary"], e.get("card"))
        if transcript:  # every call is audited after it ends (compliance/audit.py), not a sample
            conn.execute("INSERT INTO outbox (idempotency_key, kind, payload) VALUES (%s, 'audit_call', %s) "
                         "ON CONFLICT (idempotency_key) DO NOTHING",
                         (f"attempt-{attempt_id}-audit", Jsonb({"attempt_id": attempt_id})))
        if verified and transcript:
            conn.execute("INSERT INTO outbox (idempotency_key, kind, payload) VALUES (%s, 'extract_memory', %s) "
                         "ON CONFLICT (idempotency_key) DO NOTHING",
                         (f"attempt-{attempt_id}-memory", Jsonb({"attempt_id": attempt_id})))
        for hours in call_times:  # confirmed in the call by read-back; replaces the hours set on earlier calls
            conn.execute("UPDATE compliance.contact_rule SET superseded_at = now() WHERE borrower_id = %s "
                         "AND kind = 'avoid_time' AND superseded_at IS NULL", (borrower_id,))
            conn.execute("INSERT INTO compliance.contact_rule (borrower_id, kind, value, set_by) "
                         "VALUES (%s, 'avoid_time', %s, %s)", (borrower_id, Jsonb(hours), f"call:{attempt_id}"))
        if outcome == "STOP_CONTACT" or stop_requested:
            conn.execute("INSERT INTO compliance.contact_rule (borrower_id, kind, set_by) "
                         "VALUES (%s, 'stop_contact', %s)", (borrower_id, f"call:{attempt_id}"))
            # Asking us to stop revokes consent to calls on every number we hold for them.
            conn.execute("INSERT INTO compliance.consent (borrower_id, phone, channel, granted, source) "
                         "SELECT borrower_id, phone, 'voice', false, %s FROM contact_point WHERE borrower_id = %s",
                         (f"call:{attempt_id}", borrower_id))
