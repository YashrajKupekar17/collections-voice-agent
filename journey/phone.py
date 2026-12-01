"""A stand-in for placing a call and the voice bot handling it, so journeys can be tested without a phone.

A script per case gives each call's outcome. For PTP it saves a promise, as the voice bot does,
and can also post the payment, as a borrower who keeps the promise would.
"""

import json
import threading
import time
from datetime import timedelta
from pathlib import Path

from db.store import finish_attempt, save_promise


class FakePhone:
    def __init__(self, scripts, call_secs=0.0, crash_once=(), default=None, record=None, from_number="+911600000001"):
        self.from_number = from_number     # a 1600-series service number, as production India calls use
        self.scripts = {case: list(outcomes) for case, outcomes in scripts.items()}
        self.default = default             # outcome for cases without a script
        self.record = Path(record) if record else None  # provider's call log on disk: survives a worker kill
        self.call_secs = call_secs        # how long a call lasts, to test the dial limit
        self.crash_once = set(crash_once)  # cases whose next call "crashes" after dialing, before its result is saved
        self.placed = {}                   # attempt_id -> outcome: calls the provider placed (its own records)
        self.calls = {}                    # case_id -> number of calls placed
        self.in_progress = 0
        self.max_in_progress = 0
        self._lock = threading.Lock()

    def dial(self, conn, attempt_id, case_id, now, heartbeat=lambda: None):
        with self._lock:
            self.in_progress += 1
            self.max_in_progress = max(self.max_in_progress, self.in_progress)
            self.calls[case_id] = self.calls.get(case_id, 0) + 1
            script = self.scripts.get(case_id)
            step = script.pop(0) if script else self.default
        try:
            outcome, pays = (step, False) if isinstance(step, str) else step
            if self.record:
                with self._lock, self.record.open("a") as f:
                    f.write(json.dumps({"attempt_id": attempt_id, "case_id": case_id, "outcome": outcome}) + "\n")
            end = time.monotonic() + self.call_secs
            while time.monotonic() < end:  # the call is in progress; tell Temporal this worker is alive
                heartbeat()
                time.sleep(min(0.5, max(0, end - time.monotonic())))
            if outcome == "PTP":
                overdue = conn.execute("SELECT l.overdue_amount FROM collection_case c JOIN loan l ON l.id = c.loan_id "
                                       "WHERE c.id = %s", (case_id,)).fetchone()[0]
                instalments = [{"amount": float(overdue), "date": (now + timedelta(days=2)).date().isoformat()}]
                save_promise(conn, case_id, attempt_id, instalments, "link")
                if pays:
                    conn.execute("INSERT INTO payment (external_id, loan_id, amount, posted_at) "
                                 "SELECT %s, loan_id, %s, now() FROM collection_case WHERE id = %s",
                                 (f"pay-{attempt_id}", overdue, case_id))
            self.placed[attempt_id] = outcome
            if case_id in self.crash_once:
                self.crash_once.discard(case_id)
                raise ConnectionError("worker lost the call result")  # the call happened; its result isn't saved
            finish_attempt(conn, attempt_id, outcome)
        finally:
            with self._lock:
                self.in_progress -= 1

    def lookup(self, conn, attempt_id, heartbeat=lambda: None):
        """The provider's record of a call we placed (Twilio: fetch the call by its SID)."""
        if attempt_id in self.placed:
            return self.placed[attempt_id]
        for line in self.record.read_text().splitlines() if self.record and self.record.exists() else []:
            entry = json.loads(line)
            if entry["attempt_id"] == attempt_id:
                return entry["outcome"]
        return None
