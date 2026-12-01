"""Personal data in stored calls: what is removed before saving, and how long the rest is kept.

The answers to the identity check (date of birth, PIN or ZIP) are the verification secret, so they are
never stored: borrower turns before verification that carry digits, dates or spoken numbers are replaced
whole, the way Amazon Connect keeps sensitive input out of transcripts and Retell redacts them. Long
numbers and dates anywhere else are masked. Transcripts are kept 180 days, like recordings
(journey/telephony.py), then deleted; an erasure request deletes them at once.
"""

import re
from datetime import timedelta

from memory.facts import forget

TRANSCRIPT_RETENTION = timedelta(days=180)
REMOVED = "[verification answer removed]"
MONTHS = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
NUMBER_WORDS = r"(zero|oh|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|" \
               r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|" \
               r"hundred|thousand|first|second|third|fifth|eighth|ninth|twelfth)"
SECRET_HINT = re.compile(rf"\d|\b{MONTHS}\b|(\b{NUMBER_WORDS}\b[\s,-]*){{3,}}", re.I)
DATE = re.compile(rf"\b\d{{1,2}}(st|nd|rd|th)?[\s/.-]+({MONTHS}|\d{{1,2}})[\s/.,-]+\d{{2,4}}\b"
                  rf"|\b{MONTHS}\s+\d{{1,2}}(st|nd|rd|th)?,?\s+\d{{2,4}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b", re.I)
LONG_NUMBER = re.compile(r"\d[\d -]{3,}\d")


def redact(turns, verified_at=None):
    """The transcript as stored. verified_at: how many turns had been said when verification passed
    (None: never verified, so every borrower turn counts as possibly answering the check)."""
    end = len(turns) if verified_at is None else verified_at
    out = []
    for i, turn in enumerate(turns):
        text = turn["text"]
        if turn["speaker"] == "borrower" and i < end and SECRET_HINT.search(text):
            text = REMOVED
        else:
            text = LONG_NUMBER.sub("[number]", DATE.sub("[date]", text))
        out.append({**turn, "text": text})
    return out


def purge_transcripts(conn, now):
    """Deletes transcripts past retention. Returns how many."""
    return conn.execute("UPDATE attempt SET transcript = NULL WHERE transcript IS NOT NULL AND started_at < %s",
                        (now - TRANSCRIPT_RETENTION,)).rowcount


def forget_borrower(conn, borrower_id):
    """Erasure request: facts and transcripts go now. Returns the call SIDs whose recordings the caller
    must delete at the provider. Contact rules stay: they record what the borrower asked us not to do."""
    forget(conn, borrower_id)
    conn.execute("UPDATE attempt SET transcript = NULL WHERE borrower_id = %s", (borrower_id,))
    rows = conn.execute("SELECT provider_call_id FROM attempt WHERE borrower_id = %s AND recording_key IS NOT NULL",
                        (borrower_id,)).fetchall()
    return [r[0] for r in rows]
