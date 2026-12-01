"""Restarts journeys for open cases that have none: the case was created but the workflow never started
(a crash between the two in journey/start.py), or a journey failed. Run on a schedule.

Run:  uv run python -m journey.reconcile

The workflow ID is the case ID, so a journey that is already running is never started twice: Temporal
refuses the duplicate. ALLOW_DUPLICATE_FAILED_ONLY lets a failed journey start again but never re-runs one
that completed (Temporal's recommended policy for entity workflows).
"""

import asyncio

from dotenv import load_dotenv
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from compliance.rules import DIALABLE_STATES
from db.migrate import connect
from journey.workflow import QUEUE, CaseWorkflow

REUSE = WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY


async def start_journey(client, case_id):
    """Starts the case's journey. False if one is running, or one already finished (its case is handled)."""
    try:
        await client.start_workflow(CaseWorkflow.run, case_id, id=f"case-{case_id}", task_queue=QUEUE,
                                    id_reuse_policy=REUSE)
        return True
    except WorkflowAlreadyStartedError:
        return False


async def reconcile(client, db_url=None):
    """Starts a journey for every open, dialable case without one. Returns the case IDs started."""
    with connect(db_url) as conn:
        cases = [r[0] for r in conn.execute("SELECT id FROM collection_case WHERE closed_at IS NULL "
                                            "AND state = ANY(%s) ORDER BY id", (list(DIALABLE_STATES),))]
    return [case for case in cases if await start_journey(client, case)]


async def main():
    from journey.worker import TEMPORAL

    started = await reconcile(await Client.connect(TEMPORAL))
    print(f"started journeys for {len(started)} cases: {started}")


if __name__ == "__main__":
    load_dotenv()
    asyncio.run(main())
