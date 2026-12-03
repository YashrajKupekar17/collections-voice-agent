"""Store and forward for the end of a call: if Postgres is down when a call ends, its record (outcome,
transcript, escalations, turn waits) goes to a local file instead of being lost, and is written later.

The voice bot retries for RETRY_SECS first; a short blip never reaches the spool. The outbox worker replays
the spool every few seconds (outbox/worker.py). Replaying is safe to repeat: finish_call writes an outcome only
once and escalations already written during the call carry their id.
SPOOL_DIR must be on a disk that survives a restart of the bot (a volume, not a container's tmp).
"""

import json
import os
import time
import uuid
from pathlib import Path

import psycopg
from loguru import logger

SPOOL = Path(os.environ.get("SPOOL_DIR", Path(__file__).resolve().parent.parent / "spool"))
RETRY_SECS = 30


def write(record):
    SPOOL.mkdir(parents=True, exist_ok=True)
    tmp = SPOOL / f".{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(record, default=str))
    final = SPOOL / f"attempt-{record['attempt_id']}-{uuid.uuid4().hex[:6]}.json"
    tmp.rename(final)  # all or nothing: a crash mid-write leaves no half record to replay
    return final


def save_or_spool(save, record, retry_secs=RETRY_SECS, pause=2):
    """save(record) until it works or retry_secs pass; then spool it. Returns 'saved' or the spool file."""
    deadline = time.monotonic() + retry_secs
    while True:
        try:
            save(record)
            return "saved"
        except psycopg.OperationalError as e:
            if time.monotonic() >= deadline:
                path = write(record)
                logger.error(f"ALERT Postgres down at the end of attempt {record['attempt_id']}: spooled to {path} ({e})")
                return path
            time.sleep(pause)


def replay(save):
    """Writes every spooled record with save(record). Returns how many were written."""
    done = 0
    for path in sorted(SPOOL.glob("attempt-*.json")) if SPOOL.exists() else []:
        try:
            save(json.loads(path.read_text()))
        except psycopg.OperationalError:
            return done  # still down: try again later
        path.unlink()
        done += 1
        logger.info(f"replayed {path.name}")
    return done
