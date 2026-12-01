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
MAX_ROUNDS = 12      # dials per journey; the dial gate's limits end most journeys sooner
MAX_LOOPS = 200      # gate waits included: bounds the history (Temporal warns at 10,240 events)
RETRY_GAP = timedelta(hours=3)
CHECK_AFTER_CLAIM = timedelta(days=2)  # the borrower says they paid: give the payment time to post

# What the case becomes when the journey stops on a call outcome.
STOP = {
    "STOP_CONTACT": "DO_NOT_CONTACT", "WRONG_NUMBER": "UNREACHABLE", "INVALID_NUMBER": "UNREACHABLE",
    "DECEASED_REPORTED": "ESCALATED", "DISPUTE": "ESCALATED", "HARDSHIP": "ESCALATED", "DISTRESS": "ESCALATED",
    "HUMAN_REQUESTED": "ESCALATED", "COMPLAINT": "ESCALATED", "LEGAL": "ESCALATED",
    "LANGUAGE_UNSUPPORTED": "ESCALATED",
}
# What the case becomes when the dial gate stops the journey for good. case_not_dialable: the case is already
# somewhere else (promised, closed), so it is left as it is.
GATE_STOP = {"stop_contact": "DO_NOT_CONTACT", "bad_number": "UNREACHABLE", "no_consent": "ESCALATED",
             "voice_not_allowed": "ESCALATED"}

# Database steps retry until they succeed (Temporal's default: no attempt cap), backing off to once a minute,
# for up to 6 hours: a Postgres restart must not fail a journey. The gate's "stop for good" answers are
# results, not errors, so they are never retried.
STEP = {"start_to_close_timeout": timedelta(seconds=30), "schedule_to_close_timeout": timedelta(hours=6),
        "retry_policy": RetryPolicy(maximum_interval=timedelta(minutes=1))}
# A call can last 15 minutes, but a dead worker is noticed within 10 s: the dial heartbeats during the call,
# and when the heartbeats stop Temporal retries it on another worker (which looks the call up, never redials).
DIAL = {"task_queue": DIAL_QUEUE, "start_to_close_timeout": timedelta(minutes=15),
        "schedule_to_close_timeout": timedelta(hours=1), "heartbeat_timeout": timedelta(seconds=10),
        "retry_policy": RetryPolicy(maximum_interval=timedelta(minutes=1))}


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
        # Changes to the order of steps go behind workflow.patched(): journeys already running replay their
        # recorded history on this code (tests/replay). The else-branches are the earlier versions.
        counts_dials = workflow.patched("count-dials-not-waits")
        dials = 0
        for loop_no in range(1, (MAX_LOOPS if counts_dials else MAX_ROUNDS) + 1):
            if self.paid:  # the webhook signals only payments that clear the overdue amount
                await workflow.execute_activity("finish_case", args=[case_id, "CURED", "payment_received"], **STEP)
                return "CURED"
            gate = await workflow.execute_activity("gate", args=[case_id, self.now()], **STEP)
            if gate["broken"]:
                if gate["next_try"] is None:
                    return await self.stopped(case_id, gate["broken"])
                await self.wait_until(datetime.fromisoformat(gate["next_try"]))
                continue

            if counts_dials and dials >= MAX_ROUNDS:
                break
            dials += 1
            key = f"case-{case_id}-call-{dials if counts_dials else loop_no}"
            call = await workflow.execute_activity("dial", args=[case_id, key, self.now()], **DIAL)
            if call.get("broken"):  # rules changed between the gate and the dial (a queue backlog, a new flag)
                if call["next_try"] is None:
                    return await self.stopped(case_id, call["broken"])
                await self.wait_until(datetime.fromisoformat(call["next_try"]))
                continue
            outcome = call["outcome"]
            if outcome in STOP:
                await workflow.execute_activity("finish_case", args=[case_id, STOP[outcome], outcome.lower()], **STEP)
                return outcome
            if outcome == "PTP":
                if await self.promise_kept(call):
                    return "CURED"
                continue  # broken promise: follow up
            if outcome in ("CLAIMS_PAID", "PAID_ON_CALL"):
                await self.wait_until(workflow.now() + CHECK_AFTER_CLAIM)
            elif outcome == "CALLBACK_REQUESTED" and call["callback_at"]:
                await self.wait_until(datetime.fromisoformat(call["callback_at"]))
            else:  # no answer, busy, voicemail, not verified, third party, hung up, failed
                await self.wait_until(workflow.now() + RETRY_GAP)
        if workflow.patched("close-case-on-every-exit"):
            await workflow.execute_activity("finish_case", args=[case_id, "UNREACHABLE", "rounds_exhausted"], **STEP)
        return "rounds_exhausted"

    async def stopped(self, case_id, broken):
        """The gate said waiting won't help. The case is closed too, so no open case is left without a journey."""
        state = next((GATE_STOP[b] for b in broken if b in GATE_STOP), None)
        if state and workflow.patched("close-case-on-every-exit"):
            await workflow.execute_activity("finish_case", args=[case_id, state, broken[0]], **STEP)
        return f"stopped: {', '.join(broken)}"

    async def promise_kept(self, call):
        """Waits out the promise, unless a payment signal comes first. Returns True if it was kept."""
        if not workflow.patched("check-each-instalment"):
            due = datetime.fromisoformat(call["last_date"]).replace(tzinfo=workflow.now().tzinfo)
            await self.wait_until(due + timedelta(days=1))
            return await workflow.execute_activity("check_promise", args=[call["promise_id"]], **STEP) == "kept"
        # Each instalment is checked once its day has ended in the borrower's time zone and the payment had
        # time to post; the activity worked out those times (call["check_at"]).
        for i, check_at in enumerate(call["check_at"]):
            await self.wait_until(datetime.fromisoformat(check_at))
            status = await workflow.execute_activity("check_promise", args=[call["promise_id"], i], **STEP)
            if status != "on_track":
                return status == "kept"
        return False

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
