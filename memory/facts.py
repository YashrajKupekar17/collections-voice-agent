"""Borrower memory: facts the borrower told us that no other system holds (D-021).

Which facts exist is configuration (memory/fields.yaml), the way Retell and ElevenLabs let customers define
post-call fields: a lender adds or changes a field there, and the extractor, the checks and retention follow.
The field types below are code: each type knows how to check its values.

An LLM proposes facts after the call (memory/extract.py); this module decides what is kept:
- the quote must be the borrower's own words, found in one of their turns (grounding, as LangExtract does)
- the value must be allowed for its field
- if the borrower said a field twice ("the 12th... no, the 15th"), the later statement wins
- nothing is taken from an unverified call: the speaker may not have been the borrower
"""

import re
from datetime import timedelta
from pathlib import Path

import yaml
from psycopg.types.json import Jsonb

CONFIG = Path(__file__).parent / "fields.yaml"
TYPES = {"day", "time_range", "choice"}
CONTACT_RULES = {"avoid_time"}  # compliance.contact_rule kinds a field may write (time ranges the dial check reads)
CALLING_WINDOW = ("08:00", "19:00")
TIME_RANGE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
LONG_NUMBER = re.compile(r"\d[\d -]{3,}\d")  # 5+ digits: account numbers, PIN codes, years of birth
_UNITS = "first second third fourth fifth sixth seventh eighth ninth".split()
ORDINALS = {w: i + 1 for i, w in enumerate(_UNITS + "tenth eleventh twelfth thirteenth fourteenth fifteenth "
                                           "sixteenth seventeenth eighteenth nineteenth".split())}
ORDINALS |= {"twentieth": 20, "thirtieth": 30, "thirty first": 31}
ORDINALS |= {f"twenty {w}": 21 + i for i, w in enumerate(_UNITS)}


def load_fields(path=CONFIG):
    """Reads and checks the field config. A bad config fails at startup, never mid-call."""
    fields = yaml.safe_load(Path(path).read_text())["fields"]
    errors = []
    for name, f in fields.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            errors.append(f"{name}: names are lowercase words joined by _")
        if f.get("type") not in TYPES:
            errors.append(f"{name}: type must be one of {sorted(TYPES)}")
        if not f.get("describe"):
            errors.append(f"{name}: describe is required (it is the extractor's instruction)")
        if f.get("type") == "choice":
            choices = f.get("choices") or {}
            if not choices:
                errors.append(f"{name}: a choice field needs choices")
            f["choices"] = {code: c if isinstance(c, dict) else {"describe": c} for code, c in choices.items()}
        if f.get("contact_rule") and (f["contact_rule"] not in CONTACT_RULES or f.get("type") != "time_range"):
            errors.append(f"{name}: contact_rule must be one of {sorted(CONTACT_RULES)} on a time_range field")
        days = f.get("retention_days")
        if days is not None and (not isinstance(days, int) or days < 1):
            errors.append(f"{name}: retention_days is a positive number of days, or null")
        f.setdefault("show_to_agent", False)  # the safe defaults: reports only, quote kept as evidence
        f.setdefault("keep_quote", True)
    if errors:
        raise ValueError(f"{path}: " + "; ".join(errors))
    return fields


FIELDS = load_fields()


def parse(field, value, fields=None):
    """The stored value, or None if it isn't allowed for the field."""
    spec = (fields or FIELDS).get(field)
    if spec is None:
        return None
    value = str(value).strip()
    if spec["type"] == "day":
        return int(value) if value.isdigit() and 1 <= int(value) <= 31 else None
    if spec["type"] == "choice":
        return value if value in spec["choices"] else None
    if spec["type"] == "time_range":
        start, end = value[:5], value[6:]
        if not TIME_RANGE.match(value) or start >= end or start < CALLING_WINDOW[0] or end > CALLING_WINDOW[1]:
            return None
        return {"from": start, "to": end}
    return None


def days_in(quote):
    """Day numbers in the quote, as digits ("12th") or words ("twelfth"): STT may give either."""
    text = normalise(quote)
    days = {int(d) for d in re.findall(r"\d+", text)}
    for word in sorted(ORDINALS, key=len, reverse=True):  # "twenty first" before "first"
        if re.search(rf"\b{word}\b", text):
            days.add(ORDINALS[word])
            text = re.sub(rf"\b{word}\b", " ", text)
    return days


def redact(quote):
    """Masks long numbers before a quote is stored: the borrower may say an account number in the same breath."""
    return LONG_NUMBER.sub("[number]", quote)


def normalise(text):
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", text.lower().replace("’", "'")).split())


def find_quote(quote, borrower_turns):
    """Where the borrower last said the quote, as (turn, position in turn), or None.
    The position orders corrections made within one turn ("the 12th, no, the 15th")."""
    q = normalise(quote)
    if not q:
        return None
    hits = [(i, normalise(turn).rfind(q)) for i, turn in enumerate(borrower_turns) if q in normalise(turn)]
    return hits[-1] if hits else None


def keep(proposed, borrower_turns, fields=None):
    """Checks the extractor's proposals. Returns (kept, rejected): kept is {field: fact}, newest per field."""
    fields = fields or FIELDS
    kept, rejected = {}, []
    for fact in proposed:
        field, quote = fact.get("field"), fact.get("quote", "")
        value = parse(field, fact.get("value"), fields)
        turn = find_quote(quote, borrower_turns)
        if value is None:
            rejected.append({**fact, "why": "value not allowed"})
        elif turn is None:
            rejected.append({**fact, "why": "quote not in the borrower's words"})
        elif fields[field]["type"] == "day" and value not in days_in(quote):
            rejected.append({**fact, "why": "quote doesn't contain the day"})
        elif field in kept and kept[field]["turn"] > turn:
            rejected.append({**fact, "why": "said earlier, replaced later in the call"})
        else:
            if field in kept:
                rejected.append({**kept[field], "why": "replaced later in the call"})
            stored = redact(quote) if fields[field]["keep_quote"] else ""
            kept[field] = {"field": field, "value": value, "quote": stored, "turn": turn}
    return kept, rejected


def save_facts(conn, borrower_id, attempt_id, kept, said_at):
    """Writes kept facts, superseding older ones. Runs inside the caller's transaction."""
    for fact in kept.values():
        conn.execute("UPDATE borrower_fact SET superseded_at = %s "
                     "WHERE borrower_id = %s AND field = %s AND superseded_at IS NULL",
                     (said_at, borrower_id, fact["field"]))
        conn.execute("INSERT INTO borrower_fact (borrower_id, field, value, quote, attempt_id, said_at) "
                     "VALUES (%s, %s, %s, %s, %s, %s)",
                     (borrower_id, fact["field"], Jsonb(fact["value"]), fact["quote"], attempt_id, said_at))
        rule = FIELDS[fact["field"]].get("contact_rule")
        if rule:
            # The dial check reads contact rules (compliance/dial.py). One rule of this kind from calls at a
            # time: the borrower's latest words replace the earlier ones.
            conn.execute("UPDATE compliance.contact_rule SET superseded_at = %s WHERE borrower_id = %s "
                         "AND kind = %s AND set_by LIKE 'call:%%' AND superseded_at IS NULL",
                         (said_at, borrower_id, rule))
            conn.execute("INSERT INTO compliance.contact_rule (borrower_id, kind, value, set_by) "
                         "VALUES (%s, %s, %s, %s)",
                         (borrower_id, rule, Jsonb(fact["value"]), f"call:{attempt_id}"))


def load_facts(conn, borrower_id, now, for_agent=False):
    """Current facts still inside their retention period. for_agent: only fields the agent may see."""
    rows = conn.execute("SELECT field, value, said_at FROM borrower_fact "
                        "WHERE borrower_id = %s AND superseded_at IS NULL ORDER BY field",
                        (borrower_id,)).fetchall()
    return [{"field": f, "value": v, "said_on": said_at.date().isoformat()} for f, v, said_at in rows
            if not expired(f, said_at, now) and (FIELDS[f]["show_to_agent"] or not for_agent)]


def expired(field, said_at, now):
    """A field no longer in the config has no purpose left, so its facts count as expired."""
    if field not in FIELDS:
        return True
    days = FIELDS[field].get("retention_days")
    return days is not None and now - said_at > timedelta(days=days)


def purge(conn, now):
    """Deletes facts past their retention, and facts of fields removed from the config. Returns how many."""
    deleted = conn.execute("DELETE FROM borrower_fact WHERE NOT (field = ANY(%s))", (list(FIELDS),)).rowcount
    for field, spec in FIELDS.items():
        if spec.get("retention_days") is not None:
            deleted += conn.execute("DELETE FROM borrower_fact WHERE field = %s AND said_at < %s",
                                    (field, now - timedelta(days=spec["retention_days"]))).rowcount
    return deleted


def forget(conn, borrower_id):
    """Erasure request: every fact about the borrower goes. Contact rules stay: they record what the
    borrower asked us not to do, which the law requires us to keep honouring."""
    return conn.execute("DELETE FROM borrower_fact WHERE borrower_id = %s", (borrower_id,)).rowcount
