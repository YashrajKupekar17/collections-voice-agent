"""Canary check: is the canary release doing as well as stable on real calls? PROCEED, HOLD or ROLLBACK.

  uv run python -m ops.canary              (last 7 days)

Google SRE's canarying practice: a slice of real traffic on the new release, its service indicators compared
with the old release's on the same days. Rules (D-029):
- ROLLBACK if a canary call has a confirmed high-severity audit finding. Compliance failures are too rare to
  compare as rates, so one confirmed is enough; the offline gates carry most of the compliance weight.
- ROLLBACK if the canary's failed-call rate is more than twice stable's, once there are enough calls to tell.
- HOLD until both releases have enough answered calls to detect a doubling of the failed-call rate.
- PROCEED otherwise: widen the share (20% -> 50% -> 100%) and check again.
Rollback is ops/releases.yaml canary_percent: 0; the next call uses stable.
"""

import argparse
import math
from datetime import datetime, timedelta, timezone

from db.migrate import connect
from ops.release import current
from ops.slo import WAIT_SECS, calls, findings, turns

Z_ALPHA, Z_BETA = 1.96, 0.84   # 95% confidence, 80% power
FLOOR_FAILURE_RATE = 0.01      # assume at least 1% failed calls when stable has seen fewer


def calls_needed(p):
    """Answered calls per release to detect a failed-call rate rising from p to 2p (two-proportion test)."""
    q = 2 * p
    return math.ceil((Z_ALPHA + Z_BETA) ** 2 * (p * (1 - p) + q * (1 - q)) / (q - p) ** 2)


def decide(stable, canary):
    """stable/canary: dicts with worked, answered, confirmed. Returns (decision, reasons)."""
    if canary["confirmed"]:
        return "ROLLBACK", [f"{canary['confirmed']} confirmed high-severity audit finding(s) on canary calls"]
    p = max((stable["answered"] - stable["worked"]) / stable["answered"] if stable["answered"] else 0,
            FLOOR_FAILURE_RATE)
    need = calls_needed(p)
    if min(stable["answered"], canary["answered"]) < need:
        return "HOLD", [f"need {need} answered calls per release to detect a doubling of {p:.1%} failed calls; "
                        f"have stable {stable['answered']}, canary {canary['answered']}"]
    rate_s = (stable["answered"] - stable["worked"]) / stable["answered"]
    rate_c = (canary["answered"] - canary["worked"]) / canary["answered"]
    if rate_c > 2 * max(rate_s, FLOOR_FAILURE_RATE / 2):
        return "ROLLBACK", [f"canary failed calls {rate_c:.1%} vs stable {rate_s:.1%}"]
    return "PROCEED", [f"canary failed calls {rate_c:.1%} vs stable {rate_s:.1%}, no confirmed findings"]


def snapshot(conn, since, release):
    worked, answered = calls(conn, since, release.id)
    good_turns, all_turns = turns(conn, since, release.id)
    confirmed, awaiting, audited = findings(conn, since, release.id)
    return {"worked": worked, "answered": answered, "turns_ok": good_turns, "turns": all_turns,
            "confirmed": confirmed, "awaiting": awaiting, "audited": audited}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    stable, canary, percent = current()
    if canary is None or percent == 0:
        print("no canary running (ops/releases.yaml)")
        return
    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    with connect() as conn:
        s, c = snapshot(conn, since, stable), snapshot(conn, since, canary)
    for name, r, x in (("stable", stable, s), ("canary", canary, c)):
        turns_line = f"{x['turns_ok']}/{x['turns']} turns within {WAIT_SECS:.0f} s" if x["turns"] else "no turns"
        print(f"{name} {r.id}: {x['worked']}/{x['answered']} answered calls worked, {turns_line}, "
              f"{x['confirmed']} confirmed findings ({x['awaiting']} awaiting review)")
    decision, reasons = decide(s, c)
    print(f"\n{decision} (canary at {percent}%): " + "; ".join(reasons))


if __name__ == "__main__":
    main()
