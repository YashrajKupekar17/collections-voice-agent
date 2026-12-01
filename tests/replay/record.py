"""Records workflow histories for the replay test (tests/replay/test_replay.py).

Run it before changing CaseWorkflow, with the current code, and commit the JSON files:
  uv run python -m tests.replay.record
Every later version of the workflow must replay these histories without a non-determinism error. A change
that alters the order of steps must go behind workflow.patched() so journeys already running keep working.
"""

import asyncio
from pathlib import Path

import psycopg
from temporalio.testing import WorkflowEnvironment

from db.migrate import migrate
from journey.phone import FakePhone
from journey.worker import workers
from journey.workflow import QUEUE, CaseWorkflow
from tests.integration.test_db import _test_database_url
from tests.integration.test_journey import new_case

HERE = Path(__file__).parent
STORIES = {  # one history per path through the workflow
    "kept_promise": [("PTP", True)],
    "broken_promise_then_stop": [("PTP", False), "STOP_CONTACT"],
    "no_answer_then_stop": ["NO_ANSWER", "NO_ANSWER", "STOP_CONTACT"],
    "callback_then_refused_then_stop": ["CALLBACK_REQUESTED", "REFUSED", "STOP_CONTACT"],
}


async def record():
    with psycopg.connect(_test_database_url()) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS compliance CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.commit()
        migrate(conn)
        cases = dict(zip(STORIES, new_case(conn, len(STORIES))))
    phone = FakePhone({case: STORIES[name] for name, case in cases.items()})
    env = await WorkflowEnvironment.start_time_skipping()
    try:
        steps, dials = workers(env.client, phone, _test_database_url(), dial_cps=1000)
        async with steps, dials:
            for name, case in cases.items():
                handle = await env.client.start_workflow(CaseWorkflow.run, case, id=f"case-{case}", task_queue=QUEUE)
                print(name, "->", await handle.result())
                (HERE / f"{name}.json").write_text((await handle.fetch_history()).to_json())
    finally:
        await env.shutdown()


if __name__ == "__main__":
    asyncio.run(record())
