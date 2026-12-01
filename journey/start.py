"""Start a case's journey.

Usage: uv run python -m journey.start [case_id]
Without a case ID, the demo borrower (MY_PHONE_NUMBER in .env for real calls) gets a fresh case:
any open demo case is closed first, since a loan has one open case at a time.
"""

import asyncio
import sys

from dotenv import load_dotenv
from temporalio.client import Client

from db.demo import demo_case
from db.migrate import connect, migrate
from journey.activities import close_case
from journey.reconcile import start_journey
from journey.worker import TEMPORAL
from voice.bot import demo_account


def fresh_demo_case():
    account = demo_account()
    with connect() as conn:
        migrate(conn)
        old, _ = demo_case(conn, account)
        with conn.transaction():
            close_case(conn, old, "ROLLED", "demo_reset")
        case, _ = demo_case(conn, account)
    return case


async def main():
    case = int(sys.argv[1]) if len(sys.argv) > 1 else fresh_demo_case()
    client = await Client.connect(TEMPORAL)
    await start_journey(client, case)  # if this never runs (a crash), journey.reconcile starts it
    print(f"journey started for case {case}: http://localhost:8080/namespaces/default/workflows/case-{case}")


if __name__ == "__main__":
    load_dotenv()
    asyncio.run(main())
