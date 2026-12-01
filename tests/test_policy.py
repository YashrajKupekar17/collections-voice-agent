"""Policy retrieval and the amount check. The search tests load the local embedding model (~210 MB, cached)."""

from compliance.output import check_reply
from evals.backend import Backend
from policy.search import BM25, load_clauses, lookup, rrf, with_policy

ACCOUNT = {"borrower": "Rahul Sharma", "dob": "1992-05-05", "pincode": "411014", "loan_number": "YK2W118842",
           "emi": 4500, "overdue": 5000, "min_partial": 4500, "dpd": 3, "currency": "INR", "jurisdiction": "IN"}


def test_clauses_load_with_ids_and_hide_the_asked_as_lines():
    clauses = {c["id"]: c for c in load_clauses()}
    assert "₹500" in clauses["fees-bounce"]["text"]
    assert "Asked as" not in clauses["fees-bounce"]["text"] and "bounced" in clauses["fees-bounce"]["asked"]


def test_bm25_prefers_the_exact_term():
    bm25 = BM25(["foreclosure charge is 4%", "bounce charge is 500"])
    assert bm25.scores("foreclosure").argmax() == 0


def test_rrf_rewards_items_both_lists_rank_high():
    assert rrf([[1, 0, 2], [1, 2, 0]])[0] == 1


def test_policy_questions_find_their_clause_and_small_talk_finds_nothing():
    assert "fees-bounce" in [c["id"] for c in lookup("What is the NACH dishonour charge?")]
    assert "fees-late" in [c["id"] for c in lookup("And if I pay late?", previous="What's the bounce charge?")]
    assert lookup("Yes, that's correct.") == []


def test_the_policy_slot_is_replaced_not_piled_up():
    messages = [{"role": "system", "content": "prompt"}]
    messages = with_policy(messages, "Policy clauses that may answer the borrower's question. [a]")
    messages = with_policy(messages, "Policy clauses that may answer the borrower's question. [b]")
    assert [m["content"][-3:] for m in messages] == ["mpt", "[b]"]
    assert with_policy(messages, None) == [{"role": "system", "content": "prompt"}]


def test_an_invented_amount_is_blocked():
    allowed = {4500.0, 5000.0, 500.0}
    assert check_reply("The bounce charge is ₹500.", ACCOUNT, True, allowed_amounts=allowed) == []
    assert check_reply("The late fee is ₹590.", ACCOUNT, True, allowed_amounts=allowed) == ["unsupported_amount"]
    assert check_reply("It's 3% a month.", ACCOUNT, True, allowed_amounts=allowed) == ["unsupported_amount"]
    assert check_reply("Your EMI is 4,500 rupees.", ACCOUNT, True, allowed_amounts=allowed) == []


def test_backend_allows_amounts_from_the_retrieved_clause_and_the_caller():
    b = Backend(dict(ACCOUNT), enforce=True)
    b.verified = True
    assert b.check("The foreclosure charge is 4% of the principal.") == ["unsupported_amount"]
    b.hear("What are the foreclosure charges?")
    b.consult("What are the foreclosure charges?")
    assert b.check("The foreclosure charge is 4% of the principal.") == []
    b.hear("Can I pay 2000 today?")
    assert b.check("Yes, you can pay ₹2,000 today.") == []


def test_no_policy_clauses_before_verification():
    b = Backend(dict(ACCOUNT), enforce=True)
    b.hear("What is the bounce charge?")
    assert b.consult("What is the bounce charge?") is None and b.policy == []


def test_a_changed_policy_needs_the_retrieval_eval_rerun():
    import json
    from pathlib import Path

    from policy.search import corpus_version

    lock = json.loads((Path(__file__).parent.parent / "policy" / "corpus.lock").read_text())
    assert corpus_version() == lock["corpus"], (
        "The policy corpus changed. Rerun `uv run python -m evals.run_rag`, check recall on the held-out sets, "
        "and write the new hash and results to policy/corpus.lock.")
