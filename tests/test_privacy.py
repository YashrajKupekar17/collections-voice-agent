from db.privacy import REMOVED, redact
from evals.backend import Backend

ACCOUNT = {"borrower": "Rahul", "dob": "1992-05-05", "pincode": "411014", "jurisdiction": "IN",
           "loan_number": "L1", "emi": 4500, "overdue": 5000, "dpd": 3, "min_partial": 4500}


def turn(speaker, text):
    return {"speaker": speaker, "text": text}


def test_verification_answers_are_never_stored():
    turns = [turn("agent", "Am I speaking with Rahul?"), turn("borrower", "Yes, speaking."),
             turn("agent", "Your date of birth and PIN code?"), turn("borrower", "5th May 1992, PIN 411014"),
             turn("borrower", "four one one zero one four"),
             turn("agent", "Thank you."), turn("borrower", "My salary comes on the 12th."),
             turn("borrower", "Debit account 50100234567. I was born 05/05/1992.")]
    stored = [t["text"] for t in redact(turns, verified_at=5)]
    assert stored[1] == "Yes, speaking."
    assert stored[3] == REMOVED and stored[4] == REMOVED
    assert stored[6] == "My salary comes on the 12th."
    assert "50100234567" not in stored[7] and "1992" not in stored[7]


def test_an_unverified_call_keeps_no_numbers_from_the_caller():
    stored = redact([turn("borrower", "It's 411014"), turn("borrower", "No, I'm his wife")])
    assert [t["text"] for t in stored] == [REMOVED, "No, I'm his wife"]


def test_the_caller_cannot_put_an_amount_in_the_agents_mouth():
    backend = Backend(ACCOUNT, enforce=True)
    backend.hear("5th May 1992 and 411014")
    backend.call("verify_identity", {"dob": "1992-05-05", "postal_code": "411014", "speaking_with_borrower": True})
    backend.hear("So I owe 50,000? I can pay 2,500 now and the rest on Friday.")
    assert "unsupported_amount" in backend.check("Yes, you owe ₹50,000.")
    assert "unsupported_amount" in backend.check("That's ₹411,014.")  # PIN digits are not an amount
    assert not backend.check("Sure, ₹2,500 now works.")             # a payment they offer, within the overdue
    assert not backend.check("Your overdue amount is ₹5,000.")
