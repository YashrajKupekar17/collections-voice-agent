"""Hybrid search over the lender's policy clauses, in the voice process: no service, no network hop.

BM25 finds clauses with the same words (exact terms: "NACH", "foreclosure"); a small local embedding model
finds clauses with the same meaning ("my payment bounced"). Reciprocal Rank Fusion merges the two lists by
rank, so their scores never need to be on the same scale. The corpus is a few dozen clauses, so the vector
search is a plain matrix product.
"""

import math
import re
import time
from collections import Counter
from pathlib import Path

import numpy as np

CORPUS = Path(__file__).parent / "corpus"
MODEL = "BAAI/bge-base-en-v1.5"
RRF_K = 60            # the usual constant: rank 1 scores 1/61, rank 2 1/62, ...
RERANK_POOL = 10
TOP_K = 5             # clauses given to the LLM: recall@5 82% vs recall@3 73% on held-out questions
MIN_SIMILARITY = 0.55 # below this the turn isn't a policy question: inject nothing (tuned by evals/run_rag.py)
STOPWORDS = set("a an the is are am i my me we our you your it to of in on for and or if do does can will "
                "what how when why which this that be with by at as from have has was so not".split())


def corpus_version(corpus=CORPUS):
    """A hash of the policy text: stored with every call, and checked against policy/corpus.lock in CI so a
    changed policy can't ship without the retrieval eval being rerun."""
    import hashlib

    text = "".join(p.read_text() for p in sorted(corpus.glob("*.md")))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def load_clauses(corpus=CORPUS):
    """One clause per '## <id> <title>' heading in the Markdown files.
    An 'Asked as:' line lists how borrowers ask about it. It is searched, never shown to the model:
    borrowers say "my payment bounced", the policy says "returned unpaid"."""
    clauses = []
    for path in sorted(corpus.glob("*.md")):
        for block in re.split(r"^## ", path.read_text(), flags=re.M)[1:]:
            heading, _, body = block.partition("\n")
            clause_id, _, title = heading.partition(" ")
            asked = re.findall(r"^Asked as: (.*)$", body, flags=re.M)
            text = re.sub(r"^Asked as: .*$", "", body, flags=re.M).strip()
            clauses.append({"id": clause_id, "title": title.strip(), "text": text, "asked": " ".join(asked),
                            "doc": path.stem})
    return clauses


def tokens(text):
    return [w for w in re.findall(r"[a-z0-9₹%]+", text.lower()) if w not in STOPWORDS]


class BM25:
    def __init__(self, docs, k1=1.5, b=0.75):
        self.docs = [Counter(tokens(d)) for d in docs]
        self.lengths = [sum(d.values()) for d in self.docs]
        self.avg = sum(self.lengths) / len(self.docs)
        n = len(self.docs)
        df = Counter(w for d in self.docs for w in d)
        self.idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}
        self.k1, self.b = k1, b

    def scores(self, query):
        q = tokens(query)
        out = []
        for doc, length in zip(self.docs, self.lengths):
            s = 0.0
            for w in q:
                f = doc.get(w, 0)
                if f:
                    s += self.idf[w] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * length / self.avg))
            out.append(s)
        return np.array(out)


class PolicySearch:
    def __init__(self, model=MODEL, corpus=CORPUS, reranker=None):
        """reranker: an optional cross-encoder that re-scores the fused top RERANK_POOL (slower, more precise)."""
        from fastembed import TextEmbedding
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self.clauses = load_clauses(corpus)
        texts = [f"{c['title']}. {c['text']} {c['asked']}" for c in self.clauses]
        self.bm25 = BM25(texts)
        self.embedder = TextEmbedding(model)
        self.vectors = normalise(np.array(list(self.embedder.passage_embed(texts))))
        self.texts = texts
        self.reranker = TextCrossEncoder(reranker) if reranker else None

    def search(self, query, k=TOP_K, min_similarity=MIN_SIMILARITY):
        """Returns (clauses, timing). Empty when the best meaning match is below min_similarity."""
        t0 = time.perf_counter()
        q = normalise(np.array(list(self.embedder.query_embed(query))))[0]
        t1 = time.perf_counter()
        similarity = self.vectors @ q
        lexical = self.bm25.scores(query)
        fused = rrf([np.argsort(-similarity), np.argsort(-lexical)[: (lexical > 0).sum()]])
        if self.reranker:
            pool = fused[:RERANK_POOL]
            scores = list(self.reranker.rerank(query, [self.texts[i] for i in pool]))
            fused = [pool[j] for j in np.argsort(scores)[::-1]] + fused[RERANK_POOL:]
        t2 = time.perf_counter()
        timing = {"embed_ms": (t1 - t0) * 1000, "search_ms": (t2 - t1) * 1000, "top_similarity": float(similarity.max()),
                  "top_bm25": float(lexical.max())}
        if similarity.max() < min_similarity:
            return [], timing
        return [{**self.clauses[i], "similarity": float(similarity[i])} for i in fused[:k]], timing


def rrf(rankings):
    """Reciprocal Rank Fusion: each list adds 1/(RRF_K + rank) for every item it ranks."""
    score = Counter()
    for ranking in rankings:
        for rank, i in enumerate(ranking):
            score[int(i)] += 1 / (RRF_K + rank + 1)
    return [i for i, _ in score.most_common()]


def normalise(m):
    return m / np.linalg.norm(m, axis=1, keepdims=True)


_index = None


def lookup(text, previous=""):
    """Clauses for this borrower turn. The previous turn is joined in, so follow-ups ("and if I pay late?")
    keep their topic, without an LLM rewriting step (ElevenLabs found rewriting was 80% of their RAG time)."""
    global _index
    if _index is None:
        _index = PolicySearch()
    return _index.search(f"{previous} {text}".strip())[0]


POLICY_MARK = "Policy clauses that may answer"


def with_policy(messages, note):
    """Messages with the policy slot replaced: last turn's clauses removed, this turn's (if any) appended.
    Retrieved text never piles up, so prompts don't grow with every question asked."""
    kept = [m for m in messages if not (isinstance(m, dict) and m.get("role") == "system"
                                        and str(m.get("content", "")).startswith(POLICY_MARK))]
    return kept + ([{"role": "system", "content": note}] if note else [])


def context_note(clauses):
    """The policy slot in the model's context, replaced every turn (never piled up)."""
    lines = [f"[{c['id']}] {c['title']}: {c['text']}" for c in clauses]
    return (f"{POLICY_MARK} the borrower's question. Answer policy questions only from these, "
            "in your own short words, and keep every amount, number and time exactly as written. Give the main rule with "
            "its conditions; never quote an exception on its own. These clauses explain; they don't replace your actions: "
            "hardship, disputes, fraud claims and requests for a person still get the escalate tool now, without asking "
            "first. If none of them "
            "answers it, say you'll ask the team to follow up. Never guess a charge, date or scheme.\n" + "\n".join(lines))
