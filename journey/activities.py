"""Activities: the steps of a case's journey that touch the outside world (Postgres, the phone).

Temporal retries an activity that fails or times out, so each one is safe to run twice.
Times come from the workflow (`now`), never the clock here, so tests can skip days.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from temporalio import activity

from compliance.dial import check_dial
from compliance.rules import RULES
from compliance.store import contact_rules, loan_attempts, record_decision
from db.migrate import connect
from db.store import finish_attempt, move_case

# Gate results that never clear by waiting: stop the journey.
FINAL = {"stop_contact", "voice_not_allowed", "case_not_dialable", "bad_number", "no_consent"}


def case_facts(conn, case_id):
    row = conn.execute(
        "SELECT b.id, b.jurisdiction, b.timezone, c.state, c.loan_id, l.overdue_amount, cp.status, cp.consent "
        "FROM collection_case c JOIN loan l ON l.id = c.loan_id JOIN borrower b ON b.id = l.borrower_id "
        "LEFT JOIN contact_point cp ON cp.borrower_id = b.id WHERE c.id = %s ORDER BY cp.id LIMIT 1",
        (case_id,)).fetchone()
    keys = ["borrower_id", "jurisdiction", "timezone", "case_state", "loan_id", "overdue", "number_status", "consent"]
    return dict(zip(keys, row))


def next_dial_time(broken, loan, now):
    """When to ask the gate again. None: waiting won't help."""
    if FINAL & set(broken):
        return None
    local = now.astimezone(ZoneInfo(loan["timezone"]))
    start = time(RULES[loan["jurisdiction"]]["window"][0])
    if "daily_attempt_limit" in broken or ("outside_calling_window" in broken and local.time() >= start):
        return datetime.combine(local.date() + timedelta(days=1), start, tzinfo=local.tzinfo)  # tomorrow's window
    if "outside_calling_window" in broken:
        return datetime.combine(local.date(), start, tzinfo=local.tzinfo)  # before 8 AM: today's window
    if "borrower_avoid_time" in broken:
        return now + timedelta(hours=1)
    return now + timedelta(days=1)  # weekly limit or quiet period: check again tomorrow


class Activities:
    def __init__(self, phone, db_url=None):
        self.phone = phone
        self.db_url = db_url

    @activity.defn
    def gate(self, case_id: int, now: str) -> dict:
        """Checkpoint 1 before every dial, logged to the compliance store."""
        now = datetime.fromisoformat(now)
        with connect(self.db_url) as conn:
            loan = case_facts(conn, case_id)
            attempts = loan_attempts(conn, loan["loan_id"], now - timedelta(days=7))
            flags = contact_rules(conn, loan["borrower_id"])
            broken = check_dial(loan, attempts, flags, now)
            with conn.transaction():
                record_decision(conn, "dial", {"case_id": case_id, "at": now.isoformat()}, broken)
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
                loan = case_facts(conn, case_id)
                with conn.transaction():  # the row exists before the call does
                    attempt_id = conn.execute(
                        "INSERT INTO attempt (case_id, borrower_id, direction, status, dial_key, started_at) "
                        "VALUES (%s, %s, 'outbound', 'DIALING', %s, %s) RETURNING id",
                        (case_id, loan["borrower_id"], dial_key, now)).fetchone()[0]
                self.phone.dial(conn, attempt_id, case_id, datetime.fromisoformat(now), heartbeat=activity.heartbeat)
            else:
                attempt_id, status = row
                if status != "ENDED":  # we dialed, then failed before the result was written
                    activity.logger.warning(f"{dial_key}: retry finds attempt {attempt_id} unfinished; looking it up")
                    outcome = self.phone.lookup(conn, attempt_id, activity.heartbeat)
                    finish_attempt(conn, attempt_id, outcome or "CALL_FAILED", only_if_open=True)
            return call_result(conn, attempt_id)

    @activity.defn
    def check_promise(self, promise_id: int) -> str:
        """On the day after the promise: kept if payments since it was made cover the first instalment."""
        with connect(self.db_url) as conn, conn.transaction():
            case_id, status, promised, paid = conn.execute(
                "SELECT p.case_id, p.status, (p.instalments->0->>'amount')::numeric, "
                "  (SELECT coalesce(sum(amount), 0) FROM payment WHERE loan_id = c.loan_id AND posted_at >= p.created_at) "
                "FROM promise p JOIN collection_case c ON c.id = p.case_id WHERE p.id = %s FOR UPDATE OF p",
                (promise_id,)).fetchone()
            if status != "pending":  # a retry, or a newer promise replaced it
                return status
            status = "kept" if paid >= promised else "broken"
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
    outcome, callback_at = conn.execute("SELECT outcome, callback_at FROM attempt WHERE id = %s",
                                        (attempt_id,)).fetchone()
    promise = conn.execute("SELECT id, instalments FROM promise WHERE attempt_id = %s ORDER BY id DESC LIMIT 1",
                           (attempt_id,)).fetchone()
    return {"attempt_id": attempt_id, "outcome": outcome,
            "callback_at": callback_at.isoformat() if callback_at else None,
            "promise_id": promise[0] if promise else None,
            "last_date": promise[1][-1]["date"] if promise else None}
