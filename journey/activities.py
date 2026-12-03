"""Activities: the steps of a case's journey that touch the outside world (Postgres, the phone).

Temporal retries an activity that fails or times out, so each one is safe to run twice.
Times come from the workflow (`now`), never the clock here, so tests can skip days.
"""

import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from temporalio import activity

from compliance.dial import check_dial, in_window, zones
from compliance.rules import rules_for
from compliance.store import contact_rules, loan_attempts, record_decision
from db.migrate import connect
from db.store import finish_attempt, move_case

POSTING_GRACE = timedelta(days=1)  # a payment made on the promised day can post the next day (client setting)
# An escalation on the call stops the journey as this outcome (journey/workflow.py STOP: the case goes to
# ESCALATED). "Not my loan" is a dispute of the debt; reasons without an outcome of their own use COMPLAINT,
# the generic "a person must handle this" stop.
ESCALATION_OUTCOME = {"distress": "DISTRESS", "dispute": "DISPUTE", "fraud": "DISPUTE", "hardship": "HARDSHIP",
                      "human_requested": "HUMAN_REQUESTED"}

# Gate results that never clear by waiting: stop the journey.
FINAL = {"stop_contact", "voice_not_allowed", "case_not_dialable", "bad_number", "no_consent"}


def test_numbers():
    """Phones a non-production caller ID may ring (our own, for demos). Comma-separated in TEST_NUMBERS."""
    return {n.strip() for n in os.environ.get("TEST_NUMBERS", "").split(",") if n.strip()}


def case_facts(conn, case_id):
    row = conn.execute(
        "SELECT b.id, b.jurisdiction, b.timezone, c.state, c.loan_id, l.overdue_amount, cp.status, "
        "  coalesce((SELECT granted FROM compliance.consent k WHERE k.phone = cp.phone AND k.channel = 'voice' "
        "            ORDER BY k.at DESC, k.id DESC LIMIT 1), cp.consent), "
        "cp.phone, b.state, cp.timezone "
        "FROM collection_case c JOIN loan l ON l.id = c.loan_id JOIN borrower b ON b.id = l.borrower_id "
        "LEFT JOIN contact_point cp ON cp.borrower_id = b.id WHERE c.id = %s ORDER BY cp.id LIMIT 1",
        (case_id,)).fetchone()
    keys = ["borrower_id", "jurisdiction", "timezone", "case_state", "loan_id", "overdue", "number_status", "consent",
            "phone", "state", "phone_timezone"]
    facts = dict(zip(keys, row))
    facts["test_number"] = facts["phone"] in test_numbers()
    return facts


def callback_due(conn, loan_id, now):
    """The borrower asked for this call: the last call on the loan ended CALLBACK_REQUESTED, its time has come,
    and they asked within 7 days. Reg F 1006.14(b)(3)(i) leaves such calls out of the frequency limits."""
    row = conn.execute(
        "SELECT a.outcome, a.callback_at, a.ended_at FROM attempt a JOIN collection_case c ON c.id = a.case_id "
        "WHERE c.loan_id = %s AND a.status = 'ENDED' ORDER BY a.started_at DESC LIMIT 1", (loan_id,)).fetchone()
    if not row or row[0] != "CALLBACK_REQUESTED" or row[1] is None or row[2] is None:
        return False
    return row[1] - timedelta(minutes=15) <= now and now - row[2] < timedelta(days=7)


def check_now(conn, case_id, now, caller_id=None):
    """Checkpoint 1: the rules a dial at `now` would break, and everything the decision was based on, so it
    can be replayed later to show why a call was or wasn't allowed (no phone number or other personal data)."""
    loan = case_facts(conn, case_id)
    attempts = loan_attempts(conn, loan["loan_id"], now - timedelta(days=7))
    flags = contact_rules(conn, loan["borrower_id"])
    consented = callback_due(conn, loan["loan_id"], now)
    broken = check_dial(loan, attempts, flags, now, consented=consented, caller_id=caller_id)
    inputs = {"case_id": case_id, "at": now.isoformat(), "caller_id": caller_id, "callback_consented": consented,
              "loan": {k: loan[k] for k in ("jurisdiction", "state", "case_state", "number_status", "consent",
                                            "test_number")},
              "local_times": {z: now.astimezone(ZoneInfo(z)).isoformat() for z in zones(loan)},
              "attempts_7_days": [{"at": a["started_at"].isoformat(), "outcome": a["outcome"]} for a in attempts],
              "contact_rules": flags}
    return loan, broken, inputs


def next_dial_time(broken, loan, now):
    """When to ask the gate again. None: waiting won't help."""
    if FINAL & set(broken):
        return None
    local = now.astimezone(ZoneInfo(loan["timezone"]))
    rules = rules_for(loan["jurisdiction"], loan.get("state"))
    if "daily_attempt_limit" in broken:
        return next_window(rules, loan, datetime.combine(local.date() + timedelta(days=1), time(0), local.tzinfo))
    if "outside_calling_window" in broken:
        return next_window(rules, loan, now)
    if "borrower_avoid_time" in broken:
        return now + timedelta(hours=1)
    return now + timedelta(days=1)  # weekly limit or quiet period: check again tomorrow


def next_window(rules, loan, after):
    """The first quarter hour from `after` that is inside the window in every zone the borrower may be in."""
    t = after.replace(minute=after.minute - after.minute % 15, second=0, microsecond=0) + timedelta(minutes=15)
    for _ in range(4 * 48):
        if in_window(rules, zones(loan), t):
            return t
        t += timedelta(minutes=15)
    raise ValueError(f"no calling window in 48 hours for zones {zones(loan)}")  # the zones never overlap


class Activities:
    def __init__(self, phone, db_url=None):
        self.phone = phone
        self.db_url = db_url

    @activity.defn
    def gate(self, case_id: int, now: str) -> dict:
        """Checkpoint 1 before every dial, logged to the compliance store."""
        now = datetime.fromisoformat(now)
        with connect(self.db_url) as conn:
            loan, broken, inputs = check_now(conn, case_id, now)
            with conn.transaction():
                record_decision(conn, "dial", inputs, broken)
        nxt = next_dial_time(broken, loan, now) if broken else None
        return {"broken": broken, "next_try": nxt.isoformat() if nxt else None}

    @activity.defn
    def dial(self, case_id: int, dial_key: str, now: str) -> dict:
        """Places one call and returns how it ended. A retry with the same dial_key never calls twice:
        it returns the finished result, or asks the provider about the call it already placed.
        started_at is the workflow's time, the same clock the gate counts attempts with."""
        with connect(self.db_url) as conn:
            row = conn.execute("SELECT id, status FROM attempt WHERE dial_key = %s", (dial_key,)).fetchone()
            if row is None:
                # The gate ran when the dial was queued; a backlog can carry it past 7 PM. Check again at the
                # moment this worker picked the dial up (server time), with the caller ID the call will use.
                dialed_at = activity.info().started_time
                loan, broken, inputs = check_now(conn, case_id, dialed_at, getattr(self.phone, "from_number", None))
                if broken:
                    with conn.transaction():
                        record_decision(conn, "dial", inputs, broken)
                    nxt = next_dial_time(broken, loan, dialed_at)
                    return {"outcome": None, "broken": broken, "next_try": nxt.isoformat() if nxt else None}
                with conn.transaction():  # the row exists before the call does, with the decision that allowed it
                    attempt_id = conn.execute(
                        "INSERT INTO attempt (case_id, borrower_id, direction, status, dial_key, started_at, dialed_at) "
                        "VALUES (%s, %s, 'outbound', 'DIALING', %s, %s, %s) RETURNING id",
                        (case_id, loan["borrower_id"], dial_key, now, dialed_at)).fetchone()[0]
                    record_decision(conn, "dial", inputs, broken, attempt_id)
                self.phone.dial(conn, attempt_id, case_id, datetime.fromisoformat(now), heartbeat=activity.heartbeat)
            else:
                attempt_id, status = row
                if status != "ENDED":  # we dialed, then failed before the result was written
                    activity.logger.warning(f"{dial_key}: retry finds attempt {attempt_id} unfinished; looking it up")
                    outcome = self.phone.lookup(conn, attempt_id, activity.heartbeat)
                    finish_attempt(conn, attempt_id, outcome or "CALL_FAILED", only_if_open=True)
            return call_result(conn, attempt_id)

    @activity.defn
    def check_promise(self, promise_id: int, upto: int | None = None) -> str:
        """After instalment `upto` falls due: payments since the promise must cover every instalment so far.
        Returns on_track (more instalments to come), kept or broken. upto=None: the first version, which
        checked only the first instalment, for journeys started before per-instalment checks."""
        with connect(self.db_url) as conn, conn.transaction():
            case_id, status, instalments, paid = conn.execute(
                "SELECT p.case_id, p.status, p.instalments, "
                "  (SELECT coalesce(sum(amount), 0) FROM payment WHERE loan_id = c.loan_id AND posted_at >= p.created_at) "
                "FROM promise p JOIN collection_case c ON c.id = p.case_id WHERE p.id = %s FOR UPDATE OF p",
                (promise_id,)).fetchone()
            if status != "pending":  # a retry, or a newer promise replaced it
                return status
            due = instalments[: 1 if upto is None else upto + 1]
            if paid >= sum(Decimal(str(i["amount"])) for i in due) and upto is not None and upto + 1 < len(instalments):
                return "on_track"
            status = "kept" if paid >= sum(Decimal(str(i["amount"])) for i in due) else "broken"
            conn.execute("UPDATE promise SET status = %s WHERE id = %s", (status, promise_id))
            if status == "kept":
                close_case(conn, case_id, "CURED", "promise_kept")
            else:
                move_case(conn, case_id, "CONTACTING", "promise_broken")
            return status

    @activity.defn
    def finish_case(self, case_id: int, state: str, event: str) -> None:
        with connect(self.db_url) as conn, conn.transaction():
            close_case(conn, case_id, state, event)


def close_case(conn, case_id, state, event):
    """Moves the case to its final state and closes it. A retry finds it closed and does nothing."""
    if conn.execute("SELECT closed_at FROM collection_case WHERE id = %s", (case_id,)).fetchone()[0]:
        return
    move_case(conn, case_id, state, event)
    conn.execute("UPDATE collection_case SET closed_at = now() WHERE id = %s", (case_id,))


def call_result(conn, attempt_id):
    outcome, callback_at, timezone = conn.execute(
        "SELECT a.outcome, a.callback_at, b.timezone FROM attempt a JOIN borrower b ON b.id = a.borrower_id "
        "WHERE a.id = %s", (attempt_id,)).fetchone()
    promise = conn.execute("SELECT id, instalments FROM promise WHERE attempt_id = %s AND status = 'pending' "
                           "ORDER BY id DESC LIMIT 1", (attempt_id,)).fetchone()
    if promise and outcome != "PTP":
        # The promise row is the fact. The line can drop after it was saved and before the bot wrote PTP.
        outcome = "PTP"
    escalated = conn.execute("SELECT reason FROM escalation WHERE attempt_id = %s ORDER BY id LIMIT 1",
                             (attempt_id,)).fetchone()
    if escalated:
        # A person goes first, whatever outcome the model chose: "dispute" then PTP must not keep dialling.
        outcome = ESCALATION_OUTCOME.get(escalated[0], "COMPLAINT")
    return {"attempt_id": attempt_id, "outcome": outcome,
            "callback_at": callback_at.isoformat() if callback_at else None,
            "promise_id": promise[0] if promise else None,
            "last_date": promise[1][-1]["date"] if promise else None,
            "check_at": [check_time(i["date"], timezone) for i in promise[1]] if promise else None}


def check_time(day, timezone):
    """When to check an instalment: the end of its day where the borrower lives, plus posting time.
    A US borrower promising "today" has until midnight their time, not midnight UTC."""
    end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(0), ZoneInfo(timezone))
    return (end + POSTING_GRACE).isoformat()
