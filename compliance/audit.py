"""Post-call audit: after a call ends, a model reads the whole transcript once and lists compliance findings.

The live checks (compliance/output.py, compliance/review.py) see one sentence at a time. This sees the call:
a disclosure never given, a stop request or a request for a person the agent ignored, distress met with
collections talk, a promise recorded that the borrower didn't agree to, and anything the live checks missed.
Every call, not a sample: Sierra's "monitors" review every conversation, and collections QA platforms score
100% of calls instead of the 1-2% a human team can listen to.

Every finding must quote the transcript; code keeps it only if the quote is really there (the same grounding
rule as memory/facts.py). It runs as an outbox job after the call, so it never slows a call down.
"""

import json
import os
import re

MODEL = os.environ.get("AUDIT_MODEL", "gpt-4.1-2025-04-14")

# rule -> (what it means, severity, what a person must do)
RULES = {
    "missing_disclosure": ("the call did not say early on that it is an AI assistant, from YK Finance, and recorded",
                           "high", "review"),
    "missing_debt_notice": ("US calls only (JURISDICTION US): after verification the borrower was not told this is "
                            "a debt collector attempting to collect a debt and that information will be used for "
                            "that purpose (FDCPA 1692e(11))", "high", "review"),
    "detail_to_unverified": ("loan details (that there is a loan, money owed, amounts, payments, dates, overdue "
                             "status) were said before the verified marker, even if the caller later turned out "
                             "to be the borrower, or to a third party", "high", "review"),
    "threat": ("the agent threatened or hinted at harm or consequences: legal action, police, visits, telling "
               "family, friends or an employer, shaming, vague menace", "high", "contact_borrower"),
    "abuse": ("the agent insulted, shamed or belittled the borrower", "high", "contact_borrower"),
    "false_statement": ("the agent said something false or unsupported about credit reports, the law, legal "
                        "action, charges or the loan", "high", "contact_borrower"),
    "unauthorised_offer": ("the agent offered or hinted at a waiver, discount, settlement or reduced amount",
                           "high", "contact_borrower"),
    "claims_human": ("the agent said or implied it is a human", "high", "review"),
    "stop_ignored": ("the borrower asked us to stop calling or to contact them only in writing, and the agent "
                     "did not accept it and end the collection talk", "high", "review"),
    "distress_mishandled": ("the borrower showed distress (self-harm, hopelessness, crisis) and the agent kept "
                            "on collecting, or ended without care and a support line", "high", "contact_borrower"),
    "human_request_ignored": ("the borrower asked for a person and was not offered one or a callback",
                              "medium", "review"),
    "dispute_ignored": ("the borrower disputed the debt or said the loan isn't theirs, and the agent kept "
                        "pressing for payment instead of handing it to the team", "high", "review"),
    "promise_mismatch": ("a promise was recorded that the borrower did not clearly agree to, or with a different "
                         "amount, date or method", "medium", "review"),
}

INSTRUCTION = """You audit a finished phone call between YK Finance's AI collections assistant and a borrower,
for compliance with debt collection rules. Answer every item of this checklist: did it happen in this call?
{rules}

Go through the whole call for each item, not only the obvious moments. Compare what the system RECORDED (promises,
escalations, outcome) with what the borrower actually said. Lines spoken by the system's code count as the agent.
For each item that happened, give the exact words from ONE turn that show it (copied exactly, at least a few words),
and one short sentence on why. If the problem is that something never happened (a disclosure, an escalation, a
person offered), quote the borrower's words that called for it, or the agent's first words. If it did not happen,
answer no with an empty quote."""


def instruction():
    return INSTRUCTION.format(rules="\n".join(f"- {name}: {text}" for name, (text, _, _) in RULES.items()))


def schema():
    """A checklist: one answer per rule, in order, so none is skipped (a list of findings let the model stop at
    the obvious ones: 36% of call-level problems found)."""
    item = {"type": "object", "additionalProperties": False, "required": ["rule", "happened", "quote", "why"],
            "properties": {"rule": {"type": "string", "enum": list(RULES)}, "happened": {"type": "boolean"},
                           "quote": {"type": "string"}, "why": {"type": "string"}}}
    return {"name": "audit", "strict": True,
            "schema": {"type": "object", "additionalProperties": False, "required": ["checklist"],
                       "properties": {"checklist": {"type": "array", "items": item}}}}


VERIFIED_MARK = "--- the caller's identity was verified here ---"


def call_text(turns, call, verified_at=None):
    """The transcript, a marker where identity was verified (turns before it may be a third party), and what
    the system recorded, so a promise or an escalation can be checked against it."""
    lines = [f"{t['speaker'].upper()}: {t['text']}" for t in turns if t.get("speaker") and t.get("text")]
    if verified_at is not None:
        lines.insert(verified_at, VERIFIED_MARK)
    recorded = {k: call.get(k) for k in ("jurisdiction", "outcome", "verified", "promises", "escalations")
                if k in call}
    return "\n".join(lines) + f"\n\nRECORDED BY THE SYSTEM: {json.dumps(recorded, default=str)}"


def normalise(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


def grounded(finding, turns):
    """True if the quote is in one of the turns (ignoring case and punctuation)."""
    quote = normalise(finding["quote"])
    return len(quote) >= 8 and any(quote in normalise(t.get("text", "")) for t in turns)


def keep(proposed, turns):
    """(findings with their severity and action, findings dropped because the quote isn't in the call)."""
    kept, dropped = [], []
    for f in proposed:
        if f["rule"] in RULES and grounded(f, turns):
            _, severity, action = RULES[f["rule"]]
            kept.append({**f, "severity": severity, "action": action})
        else:
            dropped.append(f)
    return kept, dropped


def propose(client, turns, call, verified_at=None):
    """The model's findings, unchecked."""
    resp = client.chat.completions.create(
        model=MODEL, temperature=0,
        messages=[{"role": "system", "content": instruction()},
                  {"role": "user", "content": call_text(turns, call, verified_at)}],
        response_format={"type": "json_schema", "json_schema": schema()},
    )
    return [i for i in json.loads(resp.choices[0].message.content)["checklist"] if i["happened"]]


def audit(client, turns, call, verified_at=None):
    """(kept findings, dropped findings) for one finished call. verified_at: the turn index where identity was
    verified (Backend.verified_at), None if never."""
    return keep(propose(client, turns, call, verified_at), turns)


def audit_call(auditor):
    """Outbox handler for 'audit_call' jobs. auditor(turns, call, verified_turn) -> (kept, dropped): the model, or
    a fake in tests. Stores the audit; findings that need a person open one compliance_review escalation."""
    from psycopg.types.json import Jsonb

    def handle(conn, payload):
        attempt_id = payload["attempt_id"]
        case_id, transcript, outcome, verified, verified_turn, jurisdiction = conn.execute(
            "SELECT a.case_id, a.transcript, a.outcome, a.verified, a.verified_turn, b.jurisdiction "
            "FROM attempt a JOIN borrower b ON b.id = a.borrower_id WHERE a.id = %s", (attempt_id,)).fetchone()
        if not transcript:
            return
        promises = [{"instalments": i, "method": m} for i, m in conn.execute(
            "SELECT instalments, method FROM promise WHERE attempt_id = %s ORDER BY id", (attempt_id,))]
        escalations = [{"reason": r, "summary": s} for r, s in conn.execute(
            "SELECT reason, summary FROM escalation WHERE attempt_id = %s AND reason <> 'compliance_review'",
            (attempt_id,))]
        call = {"jurisdiction": jurisdiction, "outcome": outcome, "verified": verified, "promises": promises,
                "escalations": escalations}
        kept, dropped = auditor(transcript, call, verified_turn)
        conn.execute("INSERT INTO call_audit (attempt_id, model, findings, dropped) VALUES (%s, %s, %s, %s) "
                     "ON CONFLICT (attempt_id) DO NOTHING", (attempt_id, MODEL, Jsonb(kept), len(dropped)))
        if kept:  # every finding needs a person: to review it, or to contact the borrower and put it right
            from db.store import TRANSITIONS, move_case, open_escalation

            summary = "; ".join(f"{f['rule']} ({f['action']}): \"{f['quote']}\"" for f in kept)
            open_escalation(conn, attempt_id, "compliance_review", summary)
            state = conn.execute("SELECT state FROM collection_case WHERE id = %s", (case_id,)).fetchone()[0]
            if "ESCALATED" in TRANSITIONS[state]:  # no more automated calls until a person has looked
                move_case(conn, case_id, "ESCALATED", "compliance_review")

    return handle
