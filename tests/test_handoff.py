from datetime import datetime
from zoneinfo import ZoneInfo

from voice.handoff import (DIAL_TIMEOUT_SECS, HANDOFF_LINE, card_speech, fallback_line, handoff_line,
                           should_transfer, transfer_twiml, whisper_twiml)

IST = ZoneInfo("Asia/Kolkata")
OPEN = datetime(2026, 12, 2, 11, 0, tzinfo=IST)      # Wednesday 11 AM
CLOSED = datetime(2026, 12, 2, 20, 0, tzinfo=IST)    # Wednesday 8 PM
CARD = {"reason": "hardship", "verified": True, "account": {"overdue": 5000, "currency": "INR", "dpd": 3},
        "borrower_said": ["I lost my job in October."], "promises": [], "refused": [{"asked": "waive_fee", "rules": []}],
        "flags": ["distress"], "ai_summary": "Lost job, wants options."}


def test_transfer_only_on_a_warm_route_in_hours_on_a_phone_call_with_a_team_number(monkeypatch):
    monkeypatch.setenv("TEAM_NUMBERS", '{"assistance": "+919800000001", "collections": "+919800000002"}')
    assert should_transfer("hardship", OPEN, "CA123")
    assert not should_transfer("dispute", OPEN, "CA123")          # cold: needs an investigation first
    assert not should_transfer("hardship", CLOSED, "CA123")       # after hours: a callback instead
    assert not should_transfer("hardship", OPEN, None)            # a browser call can't be transferred
    assert not should_transfer("distress", OPEN, "CA123")         # no number for the care team


def test_the_transfer_dials_the_team_with_a_timeout_whisper_and_fallback():
    xml = transfer_twiml("https://h.example", 7, "+919800000001", "+911600000001")
    assert f'timeout="{DIAL_TIMEOUT_SECS}"' in xml and 'action="https://h.example/handoff/after/7"' in xml
    assert '<Number url="https://h.example/handoff/whisper/7">+919800000001</Number>' in xml


def test_the_whisper_reads_the_card_and_waits_for_a_key_so_voicemail_never_gets_the_caller():
    xml = whisper_twiml(CARD, "https://h.example", 7)
    assert "<Gather numDigits=\"1\"" in xml and xml.endswith("<Hangup/></Response>")
    speech = card_speech(CARD)
    assert "is verified" in speech and "I lost my job in October." in speech
    assert "The assistant's summary: Lost job" in speech and "waive fee" in speech
    unverified = card_speech({**CARD, "verified": False, "account": None})
    assert "NOT verified" in unverified and "5000" not in unverified


def test_distress_hears_the_helpline_before_the_transfer():
    assert handoff_line("distress", "IN").startswith("If you need to talk to someone right now") and "14416" in \
        handoff_line("distress", "IN")
    assert handoff_line("human_requested") == HANDOFF_LINE


def test_the_fallback_says_when_the_team_will_call():
    assert fallback_line(datetime(2026, 12, 3, 18, 0, tzinfo=IST)).endswith(
        "call you back by 6 PM on Thursday. We'll send you a text with your reference.")
