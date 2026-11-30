"""Runs case journeys. Two workers: one for the journey steps, one for dials, which runs at most DIAL_LIMIT at once.

Run:  docker compose up -d   (Postgres + Temporal)
      uv run python -m journey.worker
Start a journey:  uv run python -m journey.start <case_id>
"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.worker import Worker

from journey.activities import Activities
from journey.workflow import DIAL_QUEUE, QUEUE, CaseWorkflow

TEMPORAL = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
DIAL_LIMIT = int(os.environ.get("DIAL_LIMIT", "50"))  # the smallest of provider channels and voice workers (D-019)


def workers(client, phone, db_url=None, dial_limit=DIAL_LIMIT):
    acts = Activities(phone, db_url)
    steps = Worker(client, task_queue=QUEUE, workflows=[CaseWorkflow],
                   activities=[acts.gate, acts.check_promise, acts.finish_case],
                   activity_executor=ThreadPoolExecutor(20))
    dials = Worker(client, task_queue=DIAL_QUEUE, activities=[acts.dial],
                   activity_executor=ThreadPoolExecutor(dial_limit), max_concurrent_activities=dial_limit)
    return steps, dials


async def main():
    from journey.phone import FakePhone

    # Until telephony is wired to journeys, calls are the stand-in: every call ends with FAKE_OUTCOME.
    phone = FakePhone({}, call_secs=float(os.environ.get("FAKE_CALL_SECS", "2")),
                      default=os.environ.get("FAKE_OUTCOME", "NO_ANSWER"), record=os.environ.get("FAKE_PROVIDER_LOG"))
    client = await Client.connect(TEMPORAL)
    steps, dials = workers(client, phone)
    await asyncio.gather(steps.run(), dials.run())


if __name__ == "__main__":
    asyncio.run(main())
