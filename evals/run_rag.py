"""Retrieval eval: recall@k per category, how often ordinary turns wrongly pull in clauses, and latency.

Usage: uv run python -m evals.run_rag [model ...]        (main set, then the held-out set)
Follow-ups are searched with the previous turn joined in (no LLM rewriting step).
"""

import statistics
import sys
from pathlib import Path

import numpy as np
import yaml

from evals.stats import rate
from policy.search import MIN_SIMILARITY, MODEL, PolicySearch

QUESTIONS = Path(__file__).parent / "rag_questions.yaml"
THRESHOLDS = [0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7]


def query_text(item):
    return f"{item['previous']} {item['q']}" if item.get("previous") else item["q"]


def evaluate(spec, questions=QUESTIONS):
    """spec: embedding model, optionally +reranker (e.g. BAAI/bge-small-en-v1.5+Xenova/ms-marco-MiniLM-L-6-v2)."""
    model, _, reranker = spec.partition("+")
    search = PolicySearch(model, reranker=reranker or None)
    search.search("warm up")
    data = yaml.safe_load(questions.read_text())
    rows, times = [], []
    for category, items in data.items():
        for item in items:
            results, timing = search.search(query_text(item), k=5, min_similarity=-1)  # threshold applied below
            times.append(timing["embed_ms"] + timing["search_ms"])
            rows.append({"category": category, "gold": set(item["gold"]), "ids": [r["id"] for r in results],
                         "top": timing["top_similarity"], "bm25": timing["top_bm25"], "q": item["q"]})

    print(f"\n== {spec} on {questions.name} ({len(search.clauses)} clauses, {len(rows)} turns) ==")
    print(f"retrieval time: p50 {statistics.median(times):.1f} ms, p95 {np.percentile(times, 95):.1f} ms "
          f"(embedding the query is most of it)")
    answerable = [r for r in rows if r["gold"]]
    for category in dict.fromkeys(r["category"] for r in answerable):
        sub = [r for r in answerable if r["category"] == category]
        at1 = sum(bool(r["gold"] & set(r["ids"][:1])) for r in sub)
        at3 = sum(bool(r["gold"] & set(r["ids"][:3])) for r in sub)
        print(f"  {category:<12} recall@1 {at1}/{len(sub)}  recall@3 {at3}/{len(sub)}")
    n = len(answerable)
    at = {k: sum(bool(r["gold"] & set(r["ids"][:k])) for r in answerable) for k in (1, 3, 5)}
    for k in (1, 3, 5):
        print(f"  {'all':<12} recall@{k} {rate(at[k], n)}")

    ordinary = [r for r in rows if r["category"] == "not_a_question"]
    for gate, passes in (("dense only", lambda r, t: r["top"] >= t),
                         ("dense or BM25 >= 3", lambda r, t: r["top"] >= t or r["bm25"] >= 3)):
        print(f"  gate: {gate}. Answerable turns that get their clause / ordinary turns that pull in clauses")
        for t in THRESHOLDS:
            kept = sum(passes(r, t) and bool(r["gold"] & set(r["ids"][:5])) for r in answerable)
            noise = sum(passes(r, t) for r in ordinary)
            mark = "  <- current" if t == MIN_SIMILARITY and gate == "dense only" else ""
            print(f"    {t:.2f}: kept {rate(kept, n)}, ordinary {rate(noise, len(ordinary))}{mark}")
    misses = [r for r in answerable if not r["gold"] & set(r["ids"][:3])]
    for r in misses:
        print(f"  miss [{r['category']}] {r['q']!r} -> {r['ids']} (wanted {sorted(r['gold'])})")


if __name__ == "__main__":
    for m in sys.argv[1:] or [MODEL]:
        evaluate(m)
        evaluate(m, QUESTIONS.with_name("rag_heldout.yaml"))
        evaluate(m, QUESTIONS.with_name("rag_heldout2.yaml"))
