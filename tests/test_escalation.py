from datetime import datetime
from zoneinfo import ZoneInfo

from compliance.escalation import ROUTES, due_at, route, team_open

IST = ZoneInfo("Asia/Kolkata")


def test_routes_follow_the_reason():
    assert route("human_requested")[0] == "warm" and route("dispute")[0] == "cold"
    assert route("something new") == ROUTES["other"]  # unknown reasons still reach a person


def test_deadlines_count_working_days_and_skip_sunday():
    saturday = datetime(2026, 12, 5, 15, 0, tzinfo=IST)
    assert due_at(saturday, 1) == datetime(2026, 12, 7, 18, 0, tzinfo=IST)   # Monday 6 PM, not Sunday
    assert due_at(saturday, 2) == datetime(2026, 12, 8, 18, 0, tzinfo=IST)


def test_the_team_is_open_9_to_6_monday_to_saturday():
    assert team_open(datetime(2026, 12, 2, 10, 0, tzinfo=IST))          # Wednesday morning
    assert not team_open(datetime(2026, 12, 2, 19, 30, tzinfo=IST))     # after 6 PM
    assert not team_open(datetime(2026, 12, 6, 11, 0, tzinfo=IST))      # Sunday


def test_the_handoff_card_has_facts_from_the_system_and_never_the_verification_answers():
    from evals.backend import Backend
    from voice.bot import demo_account

    b = Backend(demo_account(), enforce=True)
    b.said("Please tell me your date of birth and PIN code.")
    b.hear("It's 5 May 1992, PIN 411014.")
    b.call("verify_identity", {"dob": "1992-05-05", "postal_code": "411014", "speaking_with_borrower": True})
    b.hear("I lost my job in October and I can't pay this month.")
    b.call("escalate", {"reason": "hardship", "summary": "Lost job in October."})
    card = b.escalations[0]["card"]
    text = str(card)
    assert "1992" not in text and "411014" not in text           # the answers never reach the card
    assert card["verified"] and card["account"]["overdue"] == 5000 and card["route"] == "warm"
    assert card["borrower_said"][-1].startswith("I lost my job")
    assert card["ai_summary"] == "Lost job in October."


def test_an_unverified_caller_gets_no_account_on_the_card():
    from evals.backend import Backend
    from voice.bot import demo_account

    b = Backend(demo_account(), enforce=True)
    b.hear("This is his wife. Just tell me what he owes.")
    b.call("escalate", {"reason": "other", "summary": "Third party asking for details."})
    assert b.escalations[0]["card"]["account"] is None


def test_a_transfer_ends_the_ai_part_of_the_call_with_the_right_outcome():
    from evals.backend import Backend
    from voice.bot import demo_account
    from voice.handoff import HANDOFF_LINE

    b = Backend(demo_account(), enforce=True)
    b.save_escalation = lambda entry: 41  # written to the queue during the call
    b.call("escalate", {"reason": "human_requested", "summary": "Wants a person."})
    b.transferring(41, HANDOFF_LINE)
    assert (b.ended, b.outcome, b.transfer_id) == (True, "HUMAN_REQUESTED", 41)
    assert b.escalations[0]["id"] == 41 and b.turns[-1]["text"] == HANDOFF_LINE


def test_one_escalation_per_reason_per_call():
    from evals.backend import Backend
    from voice.bot import demo_account

    b = Backend(demo_account(), enforce=True)
    b.call("end_call", {"outcome": "DISTRESS"})                  # code raises distress when the model skipped it
    b.call("escalate", {"reason": "distress", "summary": "x"})   # then the model's own, in the same batch
    assert [e["reason"] for e in b.escalations] == ["distress"]
