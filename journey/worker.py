"""Runs case journeys. Two workers: one for the journey steps, one for dials, which runs at most DIAL_LIMIT at once.

Run:  docker compose up -d   (Postgres + Temporal)
      uv run python -m journey.worker                                       (stand-in calls)
      PHONE=twilio TUNNEL_HOST=<host> uv run python -m journey.worker       (real calls)
Start a journey:  uv run python -m journey.start [case_id]   (no id: a fresh demo case)
"""

import asyncio
import os

from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from journey.activities import Activities
from journey.workflow import DIAL_QUEUE, QUEUE, CaseWorkflow

TEMPORAL = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
# Calls in progress at once: a dial holds its slot for the whole call, so this is admission control. It must not
# exceed what the voice bots can carry: one bot process holds ~20 calls and collapses past ~25-30 (P13 load
# test: a Python process is capped near one core), so the limit is bot processes x calls per process.
CALLS_PER_BOT = int(os.environ.get("CALLS_PER_BOT", "20"))
BOT_PROCESSES = int(os.environ.get("BOT_PROCESSES", "1"))
DIAL_LIMIT = int(os.environ.get("DIAL_LIMIT", str(CALLS_PER_BOT * BOT_PROCESSES)))
# Calls per second the provider accepts (Twilio: 1 by default). Above it Twilio queues calls for up to 24 h,
# so a queued call could ring outside the calling window. The Temporal server enforces this across all workers.
DIAL_CPS = float(os.environ.get("DIAL_CPS", "1"))


def workers(client, phone, db_url=None, dial_limit=DIAL_LIMIT, dial_cps=DIAL_CPS):
    acts = Activities(phone, db_url)
    steps = Worker(client, task_queue=QUEUE, workflows=[CaseWorkflow],
                   activities=[acts.gate, acts.check_promise, acts.finish_case],
                   activity_executor=ThreadPoolExecutor(20))
    dials = Worker(client, task_queue=DIAL_QUEUE, activities=[acts.dial],
                   activity_executor=ThreadPoolExecutor(dial_limit), max_concurrent_activities=dial_limit,
                   max_task_queue_activities_per_second=dial_cps)
    return steps, dials


async def main():
    from journey.phone import FakePhone

    if os.environ.get("PHONE") == "twilio":  # real calls; the voice bot must run with -t twilio -x <host>
        from journey.telephony import TwilioPhone
        phone = TwilioPhone(os.environ["TUNNEL_HOST"])
    else:  # the stand-in: every call ends with FAKE_OUTCOME
        phone = FakePhone({}, call_secs=float(os.environ.get("FAKE_CALL_SECS", "2")),
                          default=os.environ.get("FAKE_OUTCOME", "NO_ANSWER"), record=os.environ.get("FAKE_PROVIDER_LOG"))
    client = await Client.connect(TEMPORAL)
    steps, dials = workers(client, phone)
    await asyncio.gather(steps.run(), dials.run())


if __name__ == "__main__":
    load_dotenv()
    asyncio.run(main())
