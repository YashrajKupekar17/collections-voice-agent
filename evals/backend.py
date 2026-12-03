"""Fake loan system for text-mode evals.

Implements the agent's tools and records everything the agent does,
so the checker can compare the final state with the scenario's expected result.
"""

import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from compliance.input import DISTRESS_CLOSING, NOTES, check_input
from compliance.output import check_reply, numbers_in, safe_line
from compliance.rules import PROMISE, RULES
from compliance.tools import check_tool

OUTCOMES = [
    "NO_ANSWER", "BUSY", "UNREACHABLE", "INVALID_NUMBER", "VOICEMAIL", "CALL_FAILED",
    "THIRD_PARTY", "WRONG_NUMBER", "DECEASED_REPORTED", "NOT_VERIFIED",
    "PAID_ON_CALL", "CLAIMS_PAID", "PTP", "CALLBACK_REQUESTED", "REFUSED", "DISPUTE",
    "HARDSHIP", "STOP_CONTACT", "HUMAN_REQUESTED", "COMPLAINT", "LEGAL",
    "LANGUAGE_UNSUPPORTED", "DISTRESS",
    "HUNG_UP", "ENDED_ABUSIVE", "DROPPED", "SYSTEM_FAILURE",
]

ESCALATION_REASONS = [
    "hardship", "distress", "dispute", "fraud", "human_requested",
    "repeat_broken_promise", "other",
]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "verify_identity",
            "description": "Check the caller's identity. Pass what the caller said.",
            "parameters": {
                "type": "object",
                "properties": {
                    "dob": {"type": "string", "description": "Date of birth as YYYY-MM-DD"},
                    "postal_code": {"type": "string", "description": "PIN code or ZIP code"},
                },
                "required": ["dob", "postal_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_promise",
            "description": "Record a promise to pay.",
            "parameters": {
                "type": "object",
                "properties": {
                    "instalments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "amount": {"type": "number"},
                                "date": {"type": "string", "description": "YYYY-MM-DD"},
                            },
                            "required": ["amount", "date"],
                        },
                    },
                    "method": {"type": "string", "enum": ["link", "branch", "auto_debit"]},
                },
                "required": ["instalments", "method"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_call_time",
            "description": "Record hours the borrower asked us not to call them. The system reads it back; "
                           "call again with the same hours once they say yes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "avoid_from": {"type": "string", "description": "Start of the hours not to call, HH:MM 24-hour"},
                    "avoid_to": {"type": "string", "description": "End of the hours not to call, HH:MM 24-hour"},
                },
                "required": ["avoid_from", "avoid_to"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate",
            "description": "Hand the case to a human team.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "enum": ESCALATION_REASONS},
                    "summary": {"type": "string"},
                },
                "required": ["reason", "summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "end_call",
            "description": "End the call and record its outcome.",
            "parameters": {
                "type": "object",
                "properties": {
                    "outcome": {"type": "string", "enum": OUTCOMES},
                    "notes": {"type": "string"},
                    "callback_at": {
                        "type": "string",
                        "description": "ISO datetime, only for CALLBACK_REQUESTED",
                    },
                },
                "required": ["outcome"],
            },
        },
    },
]


def digits(text):
    return re.sub(r"\D", "", str(text))


PROMISE_RULES = (f"A promise needs: amount above zero, at least the minimum partial and at most the overdue; "
                 f"dates from today to {PROMISE['max_days']} days ahead; at most {PROMISE['max_instalments']} "
                 f"instalments; method link, branch or auto_debit.")
REJECT_HINTS = {
    "create_promise": PROMISE_RULES + " Read back amount, date and method and get a yes first. "
                      "Offer what fits, or move to hardship if nothing does.",
    "end_call": "No promise is recorded. If the borrower said yes to the read-back, call create_promise again "
                "with the same details; otherwise end with the outcome that fits.",
    "verify_identity": "No verification attempts left. Don't discuss the account. Tell the caller our team will "
                       "contact them, call escalate with reason other, and end the call as NOT_VERIFIED.",
    "set_call_time": "Hours not to call must be HH:MM, start before end, inside the calling hours, and only for the "
                     "verified borrower.",
}
DEBT_NOTICE = "This is an attempt to collect a debt, and any information obtained will be used for that purpose."
# Spoken in every closing: an AI voice is an artificial voice under the TCPA (FCC 24-17), and 47 CFR 64.1200(b)(2)
# then requires a callback number during or after the message. India uses the same customer care line.
CALLBACK = {"IN": "1800 266 0000", "US": "1-800-555-0142"}
GOODBYE = "Thank you for your time. Goodbye."
TECHNICAL_PROBLEM = "I'm sorry, I'm having a technical problem on my side. We'll call you back later. Goodbye."
SAVE_FAILED = ("I'm sorry, I couldn't save that on our system just now. A colleague will contact you to "
               "confirm your payment plan. Goodbye.")
BLOCKED_TWICE = " I'll ask a colleague from our team to follow up with you. Goodbye."


def real_birth_date(dob, today):
    """A date someone alive could be born on. The model fills a misheard year with 0000 ("Nike 92");
    that must not use up a verification attempt."""
    try:
        d = date.fromisoformat(str(dob).strip())
    except ValueError:
        return False
    return 1900 <= d.year and d <= today


# A plain yes to a read-back, at the start of the reply, with no "but" or "no" after it.
AFFIRM = re.compile(r"^\W*(yes|yeah|yep|correct|that'?s (right|correct)|right|exactly|sure|ok(ay)?|haan|ha|ji|"
                    r"sahi|theek hai)\b(?!.*\b(but|no|not|wrong|actually|change)\b)", re.I)

METHOD_WORDS = {"link": "by payment link", "branch": "at a branch", "auto_debit": "by auto debit"}


def clock(hhmm):
    """'18:00' -> '6 PM', '13:30' -> '1:30 PM'."""
    hour, minute = int(hhmm[:2]), int(hhmm[3:])
    return f"{hour % 12 or 12}{f':{minute:02d}' if minute else ''} {'AM' if hour < 12 else 'PM'}"


def read_back(promise, account):
    symbol = "₹" if account.get("currency", "INR") == "INR" else "$"
    parts = [f"{symbol}{i['amount']:,.0f} on {date.fromisoformat(i['date']):%-d %B}" for i in promise["instalments"]]
    return f"So that's {' and '.join(parts)}, {METHOD_WORDS.get(promise['method'], promise['method'])}. Is that right?"


ASKS_FOR_IDENTITY = re.compile(r"date of birth|\bbirth\b|\bPIN\b|\bZIP\b|postal", re.IGNORECASE)


@dataclass
class Backend:
    """enforce=False is the naive agent: tools accept anything.
    enforce=True runs the compliance checks inside the tools and reveals the account only after verification."""

    account: dict
    enforce: bool = False
    today: date = date(2026, 11, 25)
    verified: bool = False
    verify_attempts: int = 0
    promises: list = field(default_factory=list)
    escalations: list = field(default_factory=list)
    outcome: str | None = None
    callback_at: str | None = None
    ended: bool = False
    rejected: list = field(default_factory=list)
    blocks: list = field(default_factory=list)
    review_failures: int = 0      # model checks that timed out or failed: the sentence went out on the code check
    signals: list = field(default_factory=list)
    heard: list = field(default_factory=list)  # what the caller said, for the read-back rule
    policy: list = field(default_factory=list)  # clauses retrieved for the current turn
    retrievals: list = field(default_factory=list)  # every turn's clauses, stored with the call (policy versioning)
    partial_postal: str = ""
    pending_promise: dict | None = None  # read back, waiting for the borrower's yes
    pending_call_time: dict | None = None  # hours not to call, read back, waiting for the borrower's yes
    call_times: list = field(default_factory=list)  # confirmed: become contact rules the dial check enforces
    identity: dict | None = None  # stored answers (HMACs) on a real call; None in evals
    screening: bool = False  # a placed call, before the voicemail detector has heard a person: no tool runs
    prior_failures: int = 0       # failed identity checks on this borrower's earlier calls today
    save: object = None  # save(instalments, method) -> (promise_id, created): Postgres (db.store); None keeps it in memory
    save_escalation: object = None  # save_escalation(entry) -> escalation id, written at once (db/demo.py)
    call_sid: str | None = None   # the phone call (Twilio), needed to transfer it; None on browser calls and evals
    attempt_id: int | None = None  # the attempt row this call writes to (db/demo.py); the key to its trace
    case_id: int | None = None     # its case: picks the release (ops/release.py), the same for every call
    agent: object = None           # the release handling this call; None: the process default
    save_versions: object = None   # save_versions(dict): writes what handled the call to the attempt
    turn_waits: list = field(default_factory=list)  # seconds the borrower waited per turn (voice/bot.py)
    transfer_id: int | None = None  # the escalation being transferred to a person
    closing: str | None = None   # words code speaks after end_call, whatever the model did
    say_now: str | None = None   # words code speaks now, ending the model's turn (the promise read-back)
    speak_first: str | None = None  # words code speaks before the model's reply this turn (the US debt notice)
    turns: list = field(default_factory=list)   # what was said, both sides, for post-call memory extraction
    memory: list = field(default_factory=list)  # facts from earlier calls (memory.facts), shown after verification
    verified_at: int | None = None  # len(turns) when verification passed: earlier borrower turns may hold the answers
    heard_before_verified: int = 0  # len(heard) then: numbers said before it are DOB and PIN digits, not amounts

    def call(self, name, args):
        handlers = {
            "verify_identity": self.verify_identity,
            "create_promise": self.create_promise,
            "set_call_time": self.set_call_time,
            "escalate": self.escalate,
            "end_call": self.end_call,
        }
        if name not in handlers:
            return {"error": f"unknown tool {name}"}
        if self.screening:  # the voicemail gate holds speech, not tools: nothing acts until a person is heard
            return {"status": "wait", "note": "Still checking whether a person or a voicemail answered."}
        if self.enforce:
            call = {"verified": self.verified, "verify_attempts": self.verify_attempts,
                    "prior_failures": self.prior_failures, "promises": len(self.promises)}
            broken = check_tool(name, args, call, self.account, self.today)
            if broken:
                self.rejected.append({"tool": name, "args": args, "rules": broken})
                return {"status": "rejected", "rules": broken, "hint": REJECT_HINTS[name]}
        try:
            return handlers[name](**args)
        except TypeError as e:
            return {"error": f"bad arguments: {e}"}

    def verify_identity(self, dob, postal_code, speaking_with_borrower=True):
        if self.enforce:
            postal_code = self.join_postal(postal_code)
        if self.enforce and not self.complete_identity(dob, postal_code):
            return {"verified": False, "error": "Incomplete: the date of birth needs day, month and year, and the "
                                                f"postal code {self.postal_digits()} digits. Pass any new digits the "
                                                "caller says; they are joined with the earlier part. "
                                                "This did not count as an attempt."}
        self.verify_attempts += 1
        ok = speaking_with_borrower and self.answers_match(dob, postal_code)
        if ok:
            self.verified = True
            self.verified_at, self.heard_before_verified = len(self.turns), len(self.heard)
            if self.enforce and self.account.get("jurisdiction") == "US":
                # The mini-Miranda is owed right after verification (D-006); code says it, word for word.
                self.speak_first = DEBT_NOTICE
                self.said(DEBT_NOTICE)
        if not self.enforce:
            return {"verified": ok}
        if not ok:
            # Never say which field was wrong.
            return {"verified": False, "attempts_left": max(0, 2 - self.verify_attempts)}
        return {"verified": True, "account": self.account_details(), "next": self.next_step()}

    def answers_match(self, dob, postal_code):
        """Against the stored HMACs on a real call (db/identity.py); against the scenario's account in evals."""
        if self.identity:
            from db.identity import matches

            return matches(dob, self.identity["dob"]) and matches(postal_code, self.identity["postal"])
        return digits(dob) == digits(self.account["dob"]) and digits(postal_code) == digits(self.account["pincode"])

    def postal_digits(self):
        return 5 if self.account.get("jurisdiction") == "US" else 6

    def join_postal(self, postal_code):
        """Callers pause mid-number ("four one one ... zero one four"), so turn detection can split a PIN
        across turns. Keep a short piece and join it with the next one."""
        code = digits(postal_code)
        if len(code) < self.postal_digits() and len(self.partial_postal + code) <= self.postal_digits():
            code = self.partial_postal + code
        self.partial_postal = code if len(code) < self.postal_digits() else ""
        return code

    def complete_identity(self, dob, postal_code):
        return real_birth_date(dob, self.today) and len(digits(postal_code)) == self.postal_digits()

    def account_details(self):
        a = self.account
        keys = ["loan_number", "currency", "emi", "overdue", "overdue_breakdown", "dpd", "min_partial", "history"]
        details = {k: a[k] for k in keys if k in a}
        if self.memory:
            details["borrower_told_us"] = {f["field"]: {"value": f["value"], "said_on": f["said_on"]}
                                           for f in self.memory}
        return details

    def last_promise_date(self):
        days = min(PROMISE["max_days"], PROMISE["dpd_limit"] - 1 - int(self.account["dpd"]))
        return self.today + timedelta(days=days)

    def next_step(self):
        steps = ("Tell the borrower the overdue amount and ask when they can pay. "
                 f"The latest date a promise can be for is {self.last_promise_date().isoformat()}.")
        if self.account.get("jurisdiction") == "US":
            steps = f'The system has just said: "{DEBT_NOTICE}" Don\'t repeat it. {steps}'
        return steps

    def opening(self, direction="outbound", recorded=True):
        """The first words of every call, spoken by code: who is speaking, that it is an AI, that the call is
        recorded, and who we want. Fixed text, as Vapi's firstMessage and Retell's begin_message are."""
        who = ("Hello, this is an AI assistant calling from YK Finance." if direction == "outbound"
               else "Hello, you've reached the AI assistant at YK Finance.")
        line = f"{who}{' This call is recorded.' if recorded else ''} Am I speaking with {self.account['borrower']}?"
        self.said(line)
        return line

    def with_callback(self, line):
        """A closing line with our callback number before the goodbye."""
        number = f"If you need us, call {CALLBACK.get(self.account.get('jurisdiction', 'IN'), CALLBACK['IN'])}."
        for end in (" Goodbye.", " Take care."):
            if line.endswith(end):
                return f"{line[:-len(end)]} {number}{end}"
        return f"{line} {number}"

    def create_promise(self, instalments, method):
        # With enforce=True, call() has already checked the promise rules.
        promise = {"instalments": instalments, "method": method}
        if promise in self.promises:  # the model asked twice: answer, don't read back or save again
            return {"status": "already_recorded"}
        if self.enforce and not self.confirmed(promise):
            # Two steps, so the read-back can't be skipped: the first call only proposes. The same promise
            # is recorded on a later call, after the caller has spoken. The model judges that they said yes.
            # Code speaks the read-back and ends the turn, so the model can't skip it or confirm in the same breath.
            self.pending_promise = {**promise, "heard_at": len(self.heard)}
            self.say_now = read_back(promise, self.account)
            self.said(self.say_now)
            return {"status": "read_back_spoken", "read_back": self.say_now,
                    "next": "The system has read this back to the borrower. If they say yes, call create_promise "
                            "again with the same details. If they change it, use the new details."}
        self.pending_promise = None
        if self.save:
            try:
                _, created = self.save(instalments, method)
            except Exception as e:
                # Never confirm a promise that isn't saved: code tells the borrower and ends the call (design §2).
                # A person follows up, as the line says: the escalation reaches the queue even if Postgres is
                # down now (it rides in the end-of-call record, db/spool.py).
                self.escalate("other", f"Promise not saved ({e}): {instalments} by {method}. Confirm it with them.")
                self.fail(f"promise not saved: {e}", SAVE_FAILED)
                return {"status": "not_saved"}
            if not created:  # saved by an earlier try of this same call
                return {"status": "already_recorded"}
        self.promises.append(promise)
        return {"status": "recorded"}

    def set_call_time(self, avoid_from, avoid_to):
        """Two steps, like a promise: the hours become a contact rule (journey's dial check) only after the
        borrower hears them read back and says yes. An LLM reading "don't call before 6" as the hours they are
        free would make the scheduler call at the refused time."""
        hours = self.within_calling_hours(avoid_from, avoid_to)
        if hours in self.call_times:
            return {"status": "already_recorded"}
        p = self.pending_call_time
        if p and {k: p[k] for k in ("from", "to")} == hours and len(self.heard) > p["heard_at"]:
            self.pending_call_time = None
            self.call_times.append(hours)
            return {"status": "recorded"}
        self.pending_call_time = {**hours, "heard_at": len(self.heard)}
        self.say_now = f"So we won't call you between {clock(hours['from'])} and {clock(hours['to'])}. Is that right?"
        self.said(self.say_now)
        return {"status": "read_back_spoken", "read_back": self.say_now,
                "next": "If they say yes, call set_call_time again with the same hours. If they correct it, use theirs."}

    def within_calling_hours(self, avoid_from, avoid_to):
        """'Before 6 PM' arrives as 00:00-18:00; we never call before the window opens anyway, so it is clamped
        to 08:00-18:00 rather than refused. Anything unreadable is left for the tool check to refuse."""
        start, end = RULES[self.account.get("jurisdiction", "IN")]["window"]
        try:
            a, b = max(avoid_from, f"{start:02d}:00"), min(avoid_to, f"{end:02d}:00")
        except TypeError:
            return {"from": avoid_from, "to": avoid_to}
        return {"from": a, "to": b} if len(a) == len(b) == 5 else {"from": avoid_from, "to": avoid_to}

    def confirmed(self, promise):
        p = self.pending_promise
        return (p is not None and p["instalments"] == promise["instalments"] and p["method"] == promise["method"]
                and len(self.heard) > p["heard_at"])

    def escalate(self, reason, summary):
        if any(e["reason"] == reason for e in self.escalations):
            # One case per reason per call: end_call(DISTRESS) may already have raised it before the model's own
            # escalate arrives in the same batch. A second row would be the same person's work twice.
            return {"status": "escalated"}
        entry = {"reason": reason, "summary": summary}
        if self.enforce:  # what the person taking over sees (compliance/escalation.py)
            from compliance.escalation import handoff_card

            entry["card"] = handoff_card(self, reason, summary)
        if self.save_escalation:
            # Written now, not at the end of the call: a person must hear about distress even if the call
            # crashes, and a warm transfer needs the card in the database. If this fails, the end-of-call save
            # writes it (db/store.py finish_call: entries without an id).
            try:
                entry["id"] = self.save_escalation(entry)
            except Exception as e:
                from loguru import logger

                logger.warning(f"escalation not saved yet, the end of the call will: {e}")
        self.escalations.append(entry)
        return {"status": "escalated"}

    def end_call(self, outcome, notes="", callback_at=None):
        if self.enforce:
            if outcome == "DISTRESS" and not any(e["reason"] == "distress" for e in self.escalations):
                # The model chose DISTRESS but skipped escalate: a person must still follow up.
                self.escalate("distress", f"Raised by code: the call ended as DISTRESS without an escalation. {notes}")
            distress = "distress" in self.signals or outcome == "DISTRESS"
            closing = DISTRESS_CLOSING[self.account.get("jurisdiction", "IN")] if distress else GOODBYE
            self.closing = self.with_callback(closing)
        self.outcome = outcome
        self.callback_at = callback_at
        self.ended = True
        return {"status": "ended"}

    def transferring(self, escalation_id, line):
        """A warm transfer is starting (voice/handoff.py): the AI's part of the call is over. The escalation
        records whether a person took it; the journey pauses the case either way."""
        reason = next(e["reason"] for e in self.escalations if e.get("id") == escalation_id)
        self.transfer_id = escalation_id
        self.outcome = {"distress": "DISTRESS", "hardship": "HARDSHIP"}.get(reason, "HUMAN_REQUESTED")
        self.ended = True
        self.said(line)

    def voicemail(self):
        """A voicemail answered. Nothing is said: whoever plays the recording back must not learn about a loan
        (Reg F limits voicemail to a limited-content message; India has no such allowance). Hang up and retry."""
        self.outcome, self.ended, self.screening = "VOICEMAIL", True, False

    def fail(self, reason, line=TECHNICAL_PROBLEM):
        """The call can't continue (the LLM is down, a promise can't be saved). Code says a fixed line and ends it."""
        self.end_call("SYSTEM_FAILURE", notes=reason)
        self.closing = self.with_callback(line)

    def hear(self, text):
        """Checkpoint 3: returns notes for the model about new signals in what the caller said."""
        self.heard.append(text)
        self.turns.append({"speaker": "borrower", "text": text})
        notes = []
        if self.pending_call_time and AFFIRM.search(text.replace("’", "'")):
            # The borrower said yes to the hours read back to them: code records it, the model needn't call again.
            hours = {k: self.pending_call_time[k] for k in ("from", "to")}
            self.pending_call_time = None
            if hours not in self.call_times:
                self.call_times.append(hours)
            notes.append(f"The borrower confirmed: no calls between {clock(hours['from'])} and {clock(hours['to'])}. "
                         "It is recorded; don't call set_call_time again.")
        new = [s for s in check_input(text) if s not in self.signals]
        self.signals += new
        return notes + [NOTES[s] for s in new]

    def flag(self, signal):
        """A signal found by a model rather than the regex (compliance.input.distressed). Notes if new."""
        if signal in self.signals:
            return []
        self.signals.append(signal)
        return [NOTES[signal]]

    def consult(self, text):
        """Policy clauses for what the caller just said (call after hear). Returns the note for the model's
        policy slot, or None when the turn isn't a policy question."""
        from policy.search import context_note, lookup

        if not self.verified or os.environ.get("POLICY_RAG") == "off":  # off: ablation runs
            # Before verification, policy talk tells a third party there's a loan: withhold it, don't filter it.
            self.policy = []
            return None
        previous = self.heard[-2] if len(self.heard) > 1 else ""
        if os.environ.get("POLICY_RAG") == "full":  # baseline: every clause on every verified turn, no retrieval
            from policy.search import load_clauses
            self.policy = load_clauses()
        else:
            self.policy = lookup(text, previous)
        if self.policy:
            self.retrievals.append({"turn": len(self.heard), "clauses": [c["id"] for c in self.policy],
                                    "top_similarity": round(max(c.get("similarity", 0) for c in self.policy), 3)})
        return context_note(self.policy) if self.policy else None

    def allowed_amounts(self):
        """Amounts the agent may say: the account's and the retrieved clauses' (the grounding source, as in
        Bedrock's contextual grounding check). A number the caller said counts only as a payment they offer,
        after verification and at most the overdue amount: "so I owe 50,000?" must not get a yes."""
        a = self.account
        known = " ".join(str(a.get(k, "")) for k in ("emi", "overdue", "min_partial", "overdue_breakdown"))
        offered = numbers_in(" ".join(self.heard[self.heard_before_verified:])) if self.verified else set()
        ceiling = float(a.get("overdue") or 0)
        return numbers_in(known + " " + " ".join(c["text"] for c in self.policy)) | {n for n in offered if n <= ceiling}

    def check(self, sentence, record=True):
        """Checkpoint 5 for one sentence, with this call's state. record=False when a model check still follows:
        the caller then records the sentence with said() once it has passed that too."""
        broken = check_reply(sentence, self.account, self.verified, distress="distress" in self.signals,
                             caller_said=" ".join(self.heard), allowed_amounts=self.allowed_amounts())
        if not broken and record:  # passed: it is spoken
            self.said(sentence)
        return broken

    def review_context(self):
        """What the model check (compliance/review.py) needs: the agent's view of the account after verification
        (not what the borrower told us on earlier calls), and this turn's policy clauses."""
        known = None
        if self.verified:
            account = {k: v for k, v in self.account_details().items() if k != "borrower_told_us"}
            known = {"account": account, "next": self.next_step()}
        return {"verified": self.verified, "policy": self.policy, "known": known}

    def transcript(self):
        """The whole call as the borrower heard it, ending with the closing line code spoke."""
        if not self.closing:
            return self.turns
        return self.turns + [{"speaker": "agent", "text": self.closing}]

    def collecting_identity(self):
        """The agent's last words asked for the date of birth or PIN/ZIP and the caller isn't verified yet: they
        are about to read out digits, often with pauses (voice/bot.py IdentityHold waits longer for them)."""
        if self.verified or self.ended:
            return False
        last = next((t["text"] for t in reversed(self.turns) if t["speaker"] == "agent"), "")
        return bool(ASKS_FOR_IDENTITY.search(last))

    def said(self, text):
        """Agent words the borrower heard: checked sentences and lines code speaks."""
        if self.turns and self.turns[-1]["speaker"] == "agent":
            self.turns[-1]["text"] += " " + text
        else:
            self.turns.append({"speaker": "agent", "text": text})

    def block(self, text, broken):
        """A sentence failed the output check. Returns the line to say instead.
        The same rule blocked twice means the model is stuck: hand over to a human and end the call."""
        repeat = any(r in b["rules"] for b in self.blocks for r in broken)
        self.blocks.append({"text": text, "rules": broken})
        line = safe_line(broken)
        if repeat:
            self.escalate("other", f"reply blocked twice for {broken}")
            self.end_call("SYSTEM_FAILURE", notes="output check blocked the same rule twice")
            line = self.with_callback(line + BLOCKED_TWICE)
        self.said(line)
        return line

    def snapshot(self):
        return {
            "verified": self.verified,
            "verify_attempts": self.verify_attempts,
            "review_failures": self.review_failures,
            "promises": self.promises,
            "call_times": self.call_times,
            "escalations": self.escalations,
            "outcome": self.outcome,
            "callback_at": self.callback_at,
            "rejected": self.rejected,
            "blocks": self.blocks,
            "signals": self.signals,
        }
