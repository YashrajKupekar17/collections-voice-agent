import psycopg

from db import spool


def down(record):
    raise psycopg.OperationalError("connection refused")


def test_a_record_is_spooled_when_postgres_stays_down_and_written_once_it_is_back(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "SPOOL", tmp_path)
    record = {"attempt_id": 7, "outcome": "DISTRESS", "escalations": [{"reason": "distress", "summary": "x"}]}
    path = spool.save_or_spool(down, record, retry_secs=0, pause=0)
    assert path.exists() and not list(tmp_path.glob(".*.tmp"))   # written whole, no half files
    assert spool.replay(down) == 0 and path.exists()            # still down: kept for later
    saved = []
    assert spool.replay(saved.append) == 1 and saved == [record] and not path.exists()


def test_a_short_blip_is_retried_not_spooled(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "SPOOL", tmp_path)
    tries = []

    def flaky(record):
        tries.append(1)
        if len(tries) < 3:
            raise psycopg.OperationalError("restarting")

    assert spool.save_or_spool(flaky, {"attempt_id": 8}, retry_secs=5, pause=0) == "saved"
    assert len(tries) == 3 and not list(tmp_path.iterdir())
