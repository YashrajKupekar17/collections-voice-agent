from twilio.request_validator import RequestValidator

from voice.security import signed_by_twilio, stream_url

TOKEN = "test-auth-token"


def test_a_stream_signed_by_our_twilio_account_is_accepted():
    url = stream_url({"host": "voice.example.com"}, "/ws")
    signature = RequestValidator(TOKEN).compute_signature(url, {})
    headers = {"host": "voice.example.com", "x-twilio-signature": signature}
    assert signed_by_twilio(headers, url, TOKEN)


def test_unsigned_or_forged_streams_are_refused():
    url = stream_url({"host": "voice.example.com"}, "/ws")
    assert not signed_by_twilio({"host": "voice.example.com"}, url, TOKEN)
    other_account = RequestValidator("someone-else").compute_signature(url, {})
    assert not signed_by_twilio({"x-twilio-signature": other_account}, url, TOKEN)
    ours_for_another_host = RequestValidator(TOKEN).compute_signature("wss://evil.example.com/ws", {})
    assert not signed_by_twilio({"x-twilio-signature": ours_for_another_host}, url, TOKEN)


def test_identity_answers_are_keyed_hashes():
    import hashlib

    from db.identity import matches, secret_hash

    assert secret_hash("1992-05-05") != hashlib.sha256(b"19920505").hexdigest()  # not reversible from a table
    assert matches("1992 05 05", secret_hash("1992-05-05")) and not matches("1992-05-06", secret_hash("1992-05-05"))


def test_failed_checks_add_up_across_calls():
    from db.identity import secret_hash
    from evals.backend import Backend

    account = {"borrower": "Rahul", "jurisdiction": "IN", "loan_number": "L1", "emi": 4500, "overdue": 5000}
    backend = Backend(account, enforce=True)
    backend.identity = {"dob": secret_hash("1992-05-05"), "postal": secret_hash("411014")}
    backend.prior_failures = 2  # two failed checks on calls earlier today
    wrong = {"dob": "1990-01-01", "postal_code": "411014", "speaking_with_borrower": True}
    assert backend.call("verify_identity", wrong)["verified"] is False
    right = {"dob": "1992-05-05", "postal_code": "411014", "speaking_with_borrower": True}
    assert backend.call("verify_identity", right)["rules"] == ["verify_locked"]  # even the right answer, now


def test_a_real_call_checks_the_stored_answers():
    from db.identity import secret_hash
    from evals.backend import Backend

    account = {"borrower": "Rahul", "jurisdiction": "IN", "loan_number": "L1", "emi": 4500, "overdue": 5000,
               "dpd": 3, "min_partial": 4500, "dob": "2000-01-01", "pincode": "000000"}  # stale copy: never used once stored answers exist
    backend = Backend(account, enforce=True)
    backend.identity = {"dob": secret_hash("1992-05-05"), "postal": secret_hash("411014")}
    assert backend.call("verify_identity", {"dob": "1992-05-05", "postal_code": "411014",
                                            "speaking_with_borrower": True})["verified"] is True
