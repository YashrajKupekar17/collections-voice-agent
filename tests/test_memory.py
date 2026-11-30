from datetime import datetime, timedelta, timezone

from evals.backend import Backend
from memory.facts import expired, keep, parse

ACCOUNT = {"borrower": "Rahul", "dob": "1990-05-05", "pincode": "411014", "jurisdiction": "IN",
           "loan_number": "L1", "emi": 4500, "overdue": 5000, "dpd": 12}

TURNS = [
    "Yes, this is Rahul.",
    "My salary comes on the 12th, so I can pay after that.",
    "And please don't call me before 6, I'm at work.",
]


def test_values_must_be_allowed():
    assert parse("salary_day", "12") == 12
    assert parse("salary_day", "32") is None
    assert parse("salary_day", "twelve") is None
    assert parse("payment_method", "branch") == "branch"
    assert parse("payment_method", "cash") is None
    assert parse("avoid_time", "08:00-18:00") == {"from": "08:00", "to": "18:00"}
    assert parse("avoid_time", "18:00-08:00") is None
    assert parse("avoid_time", "after six") is None


def test_keeps_facts_grounded_in_the_borrowers_words():
    kept, rejected = keep([
        {"field": "salary_day", "value": "12", "quote": "my salary comes on the 12th"},
        {"field": "avoid_time", "value": "08:00-18:00", "quote": "don't call me before 6"},
    ], TURNS)
    assert kept["salary_day"]["value"] == 12
    assert kept["avoid_time"]["value"] == {"from": "08:00", "to": "18:00"}
    assert not rejected


def test_rejects_a_quote_the_borrower_never_said():
    kept, rejected = keep([{"field": "salary_day", "value": "15", "quote": "salary comes on the 15th"}], TURNS)
    assert not kept and rejected[0]["why"] == "quote not in the borrower's words"


def test_rejects_a_day_that_isnt_in_the_quote():
    kept, rejected = keep([{"field": "salary_day", "value": "15", "quote": "my salary comes on the 12th"}], TURNS)
    assert not kept and rejected[0]["why"] == "quote doesn't contain the day"


def test_agent_words_are_not_the_borrowers():
    # The agent asked "is your salary on the 1st?"; only borrower turns are searched.
    kept, _ = keep([{"field": "salary_day", "value": "1", "quote": "salary on the 1st"}], ["Hmm, maybe."])
    assert not kept


def test_the_later_statement_wins():
    turns = ["Salary is on the 12th.", "Sorry, actually it's the 15th now, new job."]
    proposed = [{"field": "salary_day", "value": "15", "quote": "actually it's the 15th"},
                {"field": "salary_day", "value": "12", "quote": "Salary is on the 12th"}]
    kept, rejected = keep(proposed, turns)
    assert kept["salary_day"]["value"] == 15
    assert rejected[0]["value"] == "12"


def test_a_correction_inside_one_turn_wins():
    turns = ["It comes on the 12th, no wait, the 15th."]
    proposed = [{"field": "salary_day", "value": "15", "quote": "the 15th"},
                {"field": "salary_day", "value": "12", "quote": "on the 12th"}]
    assert keep(proposed, turns)[0]["salary_day"]["value"] == 15


def test_retention_per_field():
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    assert not expired("salary_day", now - timedelta(days=100), now)
    assert expired("salary_day", now - timedelta(days=200), now)
    assert not expired("avoid_time", now - timedelta(days=2000), now)  # a legal notice never expires


def test_memory_is_shown_only_after_verification():
    backend = Backend(ACCOUNT, enforce=True)
    backend.memory = [{"field": "salary_day", "value": 12, "said_on": "2026-11-20"}]
    failed = backend.call("verify_identity", {"dob": "1990-05-06", "postal_code": "411014",
                                              "speaking_with_borrower": True})
    assert "12" not in str(failed)
    ok = backend.call("verify_identity", {"dob": "1990-05-05", "postal_code": "411014",
                                          "speaking_with_borrower": True})
    assert ok["account"]["borrower_told_us"]["salary_day"] == {"value": 12, "said_on": "2026-11-20"}


def test_transcript_records_both_sides_and_the_closing_line():
    backend = Backend(ACCOUNT, enforce=True)
    backend.check("Hello, this is Asha from YK Finance.")
    backend.hear("Yes, Rahul here.")
    backend.call("end_call", {"outcome": "CALLBACK_REQUESTED"})
    speakers = [t["speaker"] for t in backend.transcript()]
    assert speakers == ["agent", "borrower", "agent"]


def test_spoken_days_and_redacted_quotes():
    kept, _ = keep([{"field": "salary_day", "value": "21", "quote": "on the twenty-first"},
                    {"field": "payment_method", "value": "auto_debit", "quote": "account 50100234567, debit it"}],
                   ["Salary comes on the twenty-first.", "My account 50100234567, debit it from there."])
    assert kept["salary_day"]["value"] == 21
    assert kept["payment_method"]["quote"] == "account [number], debit it"
    assert not keep([{"field": "salary_day", "value": "1", "quote": "the twenty-first"}], ["the twenty-first"])[0]


def test_a_bad_config_fails_at_startup(tmp_path):
    import pytest
    from memory.facts import load_fields

    bad = tmp_path / "fields.yaml"
    bad.write_text("fields:\n  Bad Name:\n    type: colour\n  reason:\n    type: choice\n    describe: why\n")
    with pytest.raises(ValueError) as e:
        load_fields(bad)
    assert "Bad Name" in str(e.value) and "type must be" in str(e.value) and "needs choices" in str(e.value)


def test_a_new_field_needs_no_code_change(tmp_path):
    from memory.extract import instruction, schema
    from memory.facts import load_fields

    config = tmp_path / "fields.yaml"
    config.write_text("fields:\n  pay_day_of_week:\n    type: choice\n    describe: the weekday they get paid\n"
                      "    choices: {friday: Friday, saturday: Saturday}\n    retention_days: 90\n")
    fields = load_fields(config)
    assert "pay_day_of_week" in instruction(fields)
    assert schema(fields)["schema"]["properties"]["facts"]["items"]["properties"]["field"]["enum"] == ["pay_day_of_week"]
    kept, _ = keep([{"field": "pay_day_of_week", "value": "friday", "quote": "we get paid on Fridays"}],
                   ["We get paid on Fridays."], fields)
    assert kept["pay_day_of_week"]["value"] == "friday"
    assert fields["pay_day_of_week"]["show_to_agent"] is False  # hidden unless the config says otherwise


def test_reason_codes_are_from_the_config():
    kept, rejected = keep([{"field": "delinquency_reason", "value": "unemployment", "quote": "I lost my job"},
                           {"field": "delinquency_reason", "value": "lazy", "quote": "I lost my job"}],
                          ["I lost my job last month."])
    assert kept["delinquency_reason"]["value"] == "unemployment"
    assert rejected[0]["why"] == "value not allowed"


def test_avoid_time_must_be_inside_the_calling_window():
    assert parse("avoid_time", "06:00-09:00") is None
    assert parse("avoid_time", "18:00-21:00") is None


def test_sensitive_fields_keep_the_code_not_the_words():
    kept, _ = keep([{"field": "delinquency_reason", "value": "death_family", "quote": "my father passed away"}],
                   ["My father passed away last month."])
    assert kept["delinquency_reason"]["value"] == "death_family" and kept["delinquency_reason"]["quote"] == ""
