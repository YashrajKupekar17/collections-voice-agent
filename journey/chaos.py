"""Kill test on the real Temporal server: kill -9 the worker while calls are in progress, restart it,
and check that every journey finishes with exactly one call per case.

Run:  docker compose up -d
      uv run python -m journey.chaos [cases] [dial_limit]
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from temporalio.client import Client

from db.migrate import connect, migrate
from journey.worker import TEMPORAL
from journey.workflow import QUEUE, CaseWorkflow

CALL_SECS = 3
KILL_AFTER_SECS = 4
SERVER_DOWN_SECS = 15  # CHAOS=temporal: how long the Temporal server is stopped
ZONES = ["Asia/Kolkata", "Europe/London", "America/New_York", "Asia/Tokyo", "Pacific/Auckland", "Asia/Dubai"]


def daytime_zone():
    """A time zone where it's now inside India's 8 AM-7 PM calling window, so the gate lets calls through."""
    now = datetime.now(timezone.utc)
    return next(z for z in ZONES if 9 <= now.astimezone(ZoneInfo(z)).hour < 17)


def seed(conn, n, zone):
    cases, run = [], uuid.uuid4().hex[:6]
    with conn.transaction():
        for i in range(n):
            b = conn.execute("INSERT INTO borrower (lms_id, name, timezone, jurisdiction, dob_hash, postal_code_hash) "
                             "VALUES (%s, 'Chaos test', %s, 'IN', 'h', 'h') RETURNING id",
                             (f"CHAOS-{run}-{i}", zone)).fetchone()[0]
            loan = conn.execute("INSERT INTO loan (lms_id, borrower_id, emi, overdue_amount, dpd) "
                                "VALUES (%s, %s, 4500, 5000, 3) RETURNING id", (f"CHAOS-{run}-{i}", b)).fetchone()[0]
            conn.execute("INSERT INTO contact_point (borrower_id, phone) VALUES (%s, '+910000000000')", (b,))
            cases.append(conn.execute("INSERT INTO collection_case (loan_id, state) VALUES (%s, 'CONTACTING') "
                                      "RETURNING id", (loan,)).fetchone()[0])
    return cases


def start_worker(log, dial_limit):
    env = {**os.environ, "FAKE_OUTCOME": "STOP_CONTACT", "FAKE_CALL_SECS": str(CALL_SECS),
           "FAKE_PROVIDER_LOG": str(log), "DIAL_LIMIT": str(dial_limit), "DIAL_CPS": "50"}  # stand-in provider
    return subprocess.Popen([sys.executable, "-m", "journey.worker"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def main(n, dial_limit):
    log = Path(tempfile.mkdtemp()) / "provider_calls.jsonl"
    with connect() as conn:
        migrate(conn)
        cases = seed(conn, n, daytime_zone())
    client = await Client.connect(TEMPORAL)
    worker = start_worker(log, dial_limit)
    handles = [await client.start_workflow(CaseWorkflow.run, c, id=f"case-{c}", task_queue=QUEUE) for c in cases]

    await asyncio.sleep(KILL_AFTER_SECS)
    if os.environ.get("CHAOS") == "temporal":
        # The Temporal server goes away instead: workers and clients must wait it out and carry on.
        subprocess.run(["docker", "compose", "stop", "temporal"], check=True, capture_output=True)
        print(f"stopped the Temporal server after {KILL_AFTER_SECS}s for {SERVER_DOWN_SECS}s")
        await asyncio.sleep(SERVER_DOWN_SECS)
        subprocess.run(["docker", "compose", "start", "temporal"], check=True, capture_output=True)
        started = time.monotonic()
    else:
        worker.send_signal(signal.SIGKILL)  # no cleanup, no goodbye: like a machine dying
        worker.wait()
        with connect() as conn:
            mid = conn.execute("SELECT status, count(*) FROM attempt WHERE case_id = ANY(%s) GROUP BY status",
                               (cases,)).fetchall()
        print(f"killed the worker after {KILL_AFTER_SECS}s; attempts at that moment: {dict(mid)}")
        started = time.monotonic()
        worker = start_worker(log, dial_limit)
    try:
        results = await asyncio.wait_for(asyncio.gather(*(h.result() for h in handles)), timeout=180)
    finally:
        worker.terminate()
    print(f"all journeys finished {time.monotonic() - started:.1f}s after the fault was cleared")

    placed = [json.loads(line) for line in log.read_text().splitlines()]
    per_case = {c: sum(1 for p in placed if p["case_id"] == c) for c in cases}
    with connect() as conn:
        rows = dict(conn.execute("SELECT case_id, count(*) FROM attempt WHERE case_id = ANY(%s) GROUP BY case_id",
                                 (cases,)).fetchall())
    print(f"journeys: {len(results)}, results: {set(results)}")
    print(f"calls placed per case: {sorted(set(per_case.values()))} (provider log), "
          f"attempt rows per case: {sorted(set(rows.values()))}")
    double = [c for c, k in per_case.items() if k != 1]
    print("PASS: one call per case" if not double and len(results) == n else f"FAIL: cases {double}")


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 20, int(sys.argv[2]) if len(sys.argv) > 2 else 5))
