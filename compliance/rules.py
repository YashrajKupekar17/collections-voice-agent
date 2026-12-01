"""Rule settings per jurisdiction. Sources are in docs/engagement/discovery.md, section 6."""

RULES_VERSION = "2026-12-01b"

RULES = {
    "IN": {
        "window": (8, 19),           # 8 AM to 7 PM local (RBI circular DOR.ORG.REC.65, 12 Aug 2022)
        "max_attempts_per_day": 3,   # client cap, per loan
        # Service calls by banks and NBFCs come from the 1600 series (TRAI direction, 19 Nov 2025).
        # Other caller IDs may only ring allow-listed test numbers.
        "caller_id_prefix": "+911600",
    },
    "US": {
        "window": (8, 21),           # 8 AM to 9 PM local (FDCPA 1692c(a)(1), Reg F 1006.6(b)(1)(i))
        "max_attempts_7_days": 7,    # per debt (Reg F 1006.14)
        "quiet_days_after_conversation": 7,
        "needs_consent": True,       # AI voice to a mobile is an artificial voice call (TCPA, FCC 2024)
    },
}

# US state rules on top of Reg F, applied to borrowers whose address is in the state. The strictest wins.
STATE_RULES = {
    # 940 CMR 7.04(1)(f): a creditor may not call more than twice in seven days (applies to creditors, not only
    # collection agencies; Armata v. Target, Mass. 2017).
    "MA": {"max_attempts_7_days": 2},
}


def rules_for(jurisdiction, state=None):
    """The jurisdiction's rules with any state rules folded in, the stricter value winning."""
    rules = dict(RULES[jurisdiction])
    for key, value in STATE_RULES.get(state, {}).items() if jurisdiction == "US" else []:
        if key == "window":
            rules[key] = (max(rules[key][0], value[0]), min(rules[key][1], value[1]))
        else:
            rules[key] = min(rules.get(key, value), value)
    return rules


PROMISE = {
    "max_days": 7,
    "max_instalments": 2,
    "dpd_limit": 31,                 # the last promised date must come before the account reaches 31 DPD
    "methods": {"link", "branch", "auto_debit"},
}

MAX_VERIFY_ATTEMPTS = 2  # per call
MAX_FAILURES = 3         # per borrower across calls in a day (db/identity.py): then a person verifies
MAX_BROKEN_PROMISES = 2

DIALABLE_STATES = {"OPEN", "CONTACTING", "UNREACHABLE"}

# Outcomes where we spoke with the borrower. They start the US quiet period.
CONVERSATION_OUTCOMES = {
    "PAID_ON_CALL", "CLAIMS_PAID", "PTP", "CALLBACK_REQUESTED", "REFUSED", "DISPUTE",
    "HARDSHIP", "STOP_CONTACT", "HUMAN_REQUESTED", "COMPLAINT", "LEGAL", "DISTRESS",
}
