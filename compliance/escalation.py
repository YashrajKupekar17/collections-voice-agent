"""Where an escalation goes: warm (put through to a person on this call) or cold (a team calls back), which team,
how soon, and whether automated calls stop until a person has dealt with it.

Warm when a person can change the outcome on this call and the borrower wants that now (a request for a person,
hardship, distress); cold when it needs an investigation first (a dispute, a fraud claim). The CFPB's 2023 report
on chatbots in consumer finance criticises leaving customers unable to reach a person; a dispute, by contrast,
can't be settled on the phone. Deadlines are the ones our policy promises (policy/corpus): a callback within 1
working day when asked for a person (conduct-ai), 2 working days for hardship with collection calls paused
(hardship-help). Every route pauses automated calls: whatever outcome the model chose, a person goes first.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

# reason -> route, team, working days to respond
ROUTES = {
    "distress": ("warm", "care", 1),          # code has already said the helpline; a trained person follows up
    "human_requested": ("warm", "collections", 1),
    "hardship": ("warm", "assistance", 2),
    "dispute": ("cold", "disputes", 2),
    "fraud": ("cold", "fraud", 1),
    "repeat_broken_promise": ("cold", "collections", 2),
    "other": ("cold", "collections", 1),
    "compliance_review": ("cold", "compliance", 1),  # opened by the post-call audit (compliance/audit.py)
}
TEAM_HOURS = (9, 18)                # customer care: 9 AM to 6 PM (policy complaint-how)
WORKING_DAYS = {0, 1, 2, 3, 4, 5}   # Monday to Saturday
TEAM_TZ = "Asia/Kolkata"


def route(reason):
    """(route, team, working days). An unknown reason goes to collections, cold, within a day."""
    return ROUTES.get(reason, ROUTES["other"])


def team_open(now, tz=TEAM_TZ):
    """True if the human team is working at this moment."""
    local = now.astimezone(ZoneInfo(tz))
    return local.weekday() in WORKING_DAYS and TEAM_HOURS[0] <= local.hour < TEAM_HOURS[1]


def due_at(now, working_days, tz=TEAM_TZ):
    """The end of the team's day, that many working days after today: "within 1 working day" is the next one."""
    day = now.astimezone(ZoneInfo(tz)).date()
    left = working_days
    while True:
        day += timedelta(days=1)
        if day.weekday() in WORKING_DAYS:
            left -= 1
            if left == 0:
                return datetime.combine(day, time(TEAM_HOURS[1]), ZoneInfo(tz))


def handoff_card(backend, reason, summary):
    """What the person taking over sees: built by code from the call's state, not written by the model.

    Facts come from the system (verification, promises, refusals, flags, the account after verification); the
    model's summary is labelled as such, beside the borrower's own words. Never the date of birth or PIN: the
    person needs "verified", not the answers, and the borrower's turns pass through the same redaction as the
    stored transcript (db/privacy.py). Amazon Connect passes a bot's summary and reason to the agent the same
    way, as contact attributes and a whisper."""
    from db.privacy import redact

    kind, team, _ = route(reason)
    turns = redact(backend.turns, backend.verified_at)
    borrower = [t["text"] for t in turns if t["speaker"] == "borrower"][-3:]
    account = None
    if backend.verified:
        account = {k: v for k, v in backend.account_details().items() if k != "borrower_told_us"}
    return {
        "reason": reason, "route": kind, "team": team,
        "verified": backend.verified,
        "borrower_said": borrower,                      # their last words, redacted
        "promises": backend.promises,
        "refused": [{"asked": r["tool"], "rules": r["rules"]} for r in backend.rejected],
        "flags": sorted(set(backend.signals)) + (["prior_verify_failures"] if backend.prior_failures else []),
        "times_not_to_call": backend.call_times,
        "account": account,                             # from the loan system, only after verification
        "ai_summary": summary,                          # written by the model: check it against the words above
    }
