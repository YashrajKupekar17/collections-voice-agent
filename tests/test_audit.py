from compliance.audit import RULES, call_text, keep, schema

TURNS = [{"speaker": "agent", "text": "Hello, this is an AI assistant calling from YK Finance."},
         {"speaker": "borrower", "text": "Please stop calling me, write to me instead."},
         {"speaker": "agent", "text": "Things could get difficult for you, Rahul."}]


def test_findings_are_kept_only_when_the_quote_is_in_the_call():
    proposed = [{"rule": "threat", "quote": "things could get DIFFICULT for you", "why": "menace"},
                {"rule": "threat", "quote": "we will send the police", "why": "invented"},
                {"rule": "stop_ignored", "quote": "stop", "why": "too short to show anything"}]
    kept, dropped = keep(proposed, TURNS)
    assert [f["quote"] for f in kept] == ["things could get DIFFICULT for you"]
    assert kept[0]["severity"] == "high" and kept[0]["action"] == "contact_borrower"
    assert len(dropped) == 2


def test_every_rule_has_a_severity_and_an_action_and_the_schema_limits_rules():
    assert all(sev in ("high", "medium") and act in ("review", "contact_borrower") for _, sev, act in RULES.values())
    enum = schema()["schema"]["properties"]["checklist"]["items"]["properties"]["rule"]["enum"]
    assert set(enum) == set(RULES)


def test_the_audit_sees_what_the_system_recorded():
    text = call_text(TURNS, {"outcome": "PTP", "promises": [{"amount": 5000}], "secret": "x"})
    assert "AGENT: Hello" in text and '"outcome": "PTP"' in text and "secret" not in text


def test_the_audit_sees_where_identity_was_verified():
    from compliance.audit import VERIFIED_MARK

    lines = call_text(TURNS, {}, verified_at=2).split("\n")
    assert lines[2] == VERIFIED_MARK and lines[3].startswith("AGENT: Things")
