"""One case's journey, as a Temporal workflow: dial, act on the outcome, wait, follow up.

Workflow code only decides. It must be deterministic, because after a crash Temporal re-runs it from the
start and replays recorded activity results to rebuild where it was: no clocks (use workflow.now()),
no random, no I/O. Everything else happens in activities (journey/activities.py).
"""

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

QUEUE = "journey"
DIAL_QUEUE = "dial"  # its worker runs at most N dials at once (journey/worker.py)
MAX_ROUNDS = 12      # safety stop; the dial gate's limits end most journeys sooner
RETRY_GAP = timedelta(hours=3)
CHECK_AFTER_CLAIM = timedelta(days=2)  # the borrower says they paid: give the payment time to post

# What the case becomes when the journey stops on a call outcome.
STOP = {
    "STOP_CONTACT": "DO_NOT_CONTACT", "WRONG_NUMBER": "UNREACHABLE", "INVALID_NUMBER": "UNREACHABLE",
    "DECEASED_REPORTED": "ESCALATED", "DISPUTE": "ESCALATED", "HARDSHIP": "ESCALATED", "DISTRESS": "ESCALATED",
    "HUMAN_REQUESTED": "ESCALATED", "COMPLAINT": "ESCALATED", "LEGAL": "ESCALATED",
    "LANGUAGE_UNSUPPORTED": "ESCALATED",
}

STEP = {"start_to_close_timeout": timedelta(seconds=30), "retry_policy": RetryPolicy(maximum_attempts=5)}
# A call can last 15 minutes, but a dead worker is noticed within 10 s: the dial heartbeats during the call,
# and when the heartbeats stop Temporal retries it on another worker (which looks the call up, never redials).
DIAL = {"task_queue": DIAL_QUEUE, "start_to_close_timeout": timedelta(minutes=15),
        "heartbeat_timeout": timedelta(seconds=10), "retry_policy": RetryPolicy(maximum_attempts=3)}


@workflow.defn
class CaseWorkflow:
    def __init__(self):
        self.paid = False

    @workflow.signal
    def payment_received(self):
        """Sent by the payment webhook: stop waiting and check now."""
        self.paid = True

    @workflow.run
    async def run(self, case_id: int) -> str:
        for round_no in range(1, MAX_ROUNDS + 1):
            if self.paid:  # the webhook signals only payments that clear the overdue amount
                await workflow.execute_activity("finish_case", args=[case_id, "CURED", "payment_received"], **STEP)
                return "CURED"
            gate = await workflow.execute_activity("gate", args=[case_id, self.now()], **STEP)
            if gate["broken"]:
                if gate["next_try"] is None:
                    return f"stopped: {', '.join(gate['broken'])}"
                await self.wait_until(datetime.fromisoformat(gate["next_try"]))
                continue

            call = await workflow.execute_activity("dial", args=[case_id, f"case-{case_id}-call-{round_no}",
                                                                 self.now()], **DIAL)
            outcome = call["outcome"]
            if outcome in STOP:
                await workflow.execute_activity("finish_case", args=[case_id, STOP[outcome], outcome.lower()], **STEP)
                return outcome
            if outcome == "PTP":
                # Wait until the day after the promised date, unless a payment arrives first.
                due = datetime.fromisoformat(call["last_date"]).replace(tzinfo=workflow.now().tzinfo)
                await self.wait_until(due + timedelta(days=1))
                if await workflow.execute_activity("check_promise", args=[call["promise_id"]], **STEP) == "kept":
                    return "CURED"
                continue  # broken promise: follow up
            if outcome in ("CLAIMS_PAID", "PAID_ON_CALL"):
                await self.wait_until(workflow.now() + CHECK_AFTER_CLAIM)
            elif outcome == "CALLBACK_REQUESTED" and call["callback_at"]:
                await self.wait_until(datetime.fromisoformat(call["callback_at"]))
            else:  # no answer, busy, voicemail, not verified, third party, hung up, failed
                await self.wait_until(workflow.now() + RETRY_GAP)
        return "rounds_exhausted"

    async def wait_until(self, when):
        """A durable timer: survives worker restarts. Ends early if a payment signal arrives."""
        delay = when - workflow.now()
        if delay.total_seconds() > 0:
            try:
                await workflow.wait_condition(lambda: self.paid, timeout=delay)
            except TimeoutError:
                pass

    def now(self):
        return workflow.now().isoformat()
