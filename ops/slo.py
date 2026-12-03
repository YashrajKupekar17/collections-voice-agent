"""SLO report: each service level indicator against its target, and how much error budget is left.

  uv run python -m ops.slo              (last 28 days)
  uv run python -m ops.slo --days 7

Three SLOs, one each for how the call feels, whether it works and whether it is lawful (D-027):
1. Turns where the borrower waited at most 3.0 s for the agent's first audio: 95%.
2. Answered calls that ended with a real outcome (not SYSTEM_FAILURE or DROPPED, none missing, no wait over
   10 s): 99%.
3. (a) Confirmed high-severity audit findings: at most 1 per 1,000 audited calls.
   (b) Escalations a person handled by their deadline: 99%.
The error budget is what the target allows to go wrong (1% of answered calls for a 99% target). When it is
spent, releases stop until reliability is back (Google SRE practice).
"""

import argparse
from datetime import datetime, timedelta, timezone

from db.migrate import connect

WAIT_SECS = 3.0
SILENCE_SECS = 10.0
NOT_ANSWERED = ("NO_ANSWER", "BUSY", "UNREACHABLE", "INVALID_NUMBER", "VOICEMAIL", "CALL_FAILED")
FAILED = ("SYSTEM_FAILURE", "DROPPED")


RELEASE = "(%(release)s::text IS NULL OR versions->>'release' = %(release)s)"  # all calls, or one release's


def turns(conn, since, release=None):
    good, total = conn.execute(
        "SELECT count(*) FILTER (WHERE w::float <= %(wait)s), count(*) FROM attempt, jsonb_array_elements_text(turn_waits) w "
        f"WHERE ended_at >= %(since)s AND turn_waits IS NOT NULL AND {RELEASE}",
        {"wait": WAIT_SECS, "since": since, "release": release}).fetchone()
    return good, total


def calls(conn, since, release=None):
    """(calls that worked, answered calls). Answered: someone picked up (not voicemail, busy or no answer)."""
    good, total = conn.execute(
        "SELECT count(*) FILTER (WHERE outcome IS NOT NULL AND outcome <> ALL(%(failed)s) AND NOT EXISTS ("
        "    SELECT 1 FROM jsonb_array_elements_text(coalesce(turn_waits, '[]')) w WHERE w::float > %(silence)s)), "
        "count(*) FROM attempt WHERE ended_at >= %(since)s AND status = 'ENDED' "
        f"AND (outcome IS NULL OR outcome <> ALL(%(not_answered)s)) AND {RELEASE}",
        {"failed": list(FAILED), "silence": SILENCE_SECS, "since": since, "not_answered": list(NOT_ANSWERED),
         "release": release}).fetchone()
    return good, total


def findings(conn, since, release=None):
    """(confirmed high-severity audits, awaiting review, audited calls)."""
    return conn.execute(
        "SELECT count(*) FILTER (WHERE a.high AND e.resolution = 'confirmed'), "
        "       count(*) FILTER (WHERE a.high AND e.id IS NOT NULL AND e.handled_at IS NULL), count(*) "
        "FROM (SELECT ca.attempt_id, ca.created_at, EXISTS (SELECT 1 FROM jsonb_array_elements(ca.findings) f "
        "      WHERE f->>'severity' = 'high') AS high FROM call_audit ca JOIN attempt t ON t.id = ca.attempt_id "
        "      WHERE (%(release)s::text IS NULL OR t.versions->>'release' = %(release)s)) a "
        "LEFT JOIN escalation e ON e.attempt_id = a.attempt_id AND e.reason = 'compliance_review' "
        "WHERE a.created_at >= %(since)s", {"since": since, "release": release}).fetchone()


def escalations(conn, since, now):
    """(handled by the deadline, escalations whose deadline has passed, still open and overdue)."""
    return conn.execute(
        "SELECT count(*) FILTER (WHERE handled_at <= due_at), count(*), "
        "       count(*) FILTER (WHERE handled_at IS NULL) "
        "FROM escalation WHERE due_at >= %s AND due_at <= %s", (since, now)).fetchone()


def budget_left(bad, total, target):
    """Share of the error budget not yet spent, or None with no data."""
    if not total:
        return None
    allowed = (1 - target) * total
    return 1 - bad / allowed if allowed else (1.0 if not bad else float("-inf"))


def report(conn, now=None, days=28):
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = []
    good, total = turns(conn, since)
    rows.append(("turns answered within 3.0 s", good, total, 0.95))
    good, total = calls(conn, since)
    rows.append(("answered calls that worked", good, total, 0.99))
    good, total, open_overdue = escalations(conn, since, now)
    rows.append(("escalations handled by deadline", good, total, 0.99))
    confirmed, awaiting, audited = findings(conn, since)
    return rows, (confirmed, awaiting, audited), open_overdue


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=28)
    args = parser.parse_args()
    with connect() as conn:
        rows, (confirmed, awaiting, audited), open_overdue = report(conn, days=args.days)
    print(f"SLOs over the last {args.days} days\n")
    print(f"{'SLI':<34} {'value':>16} {'target':>8} {'budget left':>12}")
    for name, good, total, target in rows:
        value = f"{good}/{total} ({100 * good / total:.1f}%)" if total else "no data"
        left = budget_left(total - good, total, target)
        print(f"{name:<34} {value:>16} {target:>8.0%} {('-' if left is None else f'{left:.0%}'):>12}")
    allowed = audited / 1000
    print(f"{'confirmed high-severity findings':<34} {f'{confirmed} in {audited} calls':>16} {'<=1/1k':>8} "
          f"{('-' if not audited else f'{1 - confirmed / allowed:.0%}' if allowed else '-'):>12}")
    print(f"\nawaiting review: {awaiting} high-severity audit findings; open and past deadline: {open_overdue} escalations")


if __name__ == "__main__":
    main()
