# P8 result: policy answers from the lender's documents

Date: 2026-11-30. Design: D-020.

## What was built

- `policy/corpus/`: the lender's policies as Markdown, one clause per heading (24 clauses: charges, repayment, hardship, conduct and complaints). Each clause has an "Asked as" line, how borrowers ask about it. It is searched, never shown to the model.
- `policy/search.py`: hybrid search inside the voice process. BM25 plus a local embedding model (bge-base-en-v1.5, ONNX via fastembed), merged with Reciprocal Rank Fusion. No vector database, no network hop.
- Retrieval runs on every borrower turn after verification. The top 5 clauses go into one policy slot in the model's context, replaced each turn. Nothing before verification: policy talk would tell a third party there's a loan.
- Output check: any money amount or rate the agent says must appear in the account, this turn's clauses or the caller's words.
- The account carries an overdue breakdown ("EMI 4500 + bounce charge 500"), as a loan system provides.

## Retrieval measurements (`evals/run_rag.py`)

Two question sets: the main set (64 turns) was visible while writing the "Asked as" lines; the held-out set (26 turns) was written afterwards in new words and tuned nothing. Held-out is the honest number.

| Setup | Held-out recall@3 | recall@5 | p95 time |
|---|---|---|---|
| bge-small-en-v1.5 | 64% | 82% | 7 ms |
| **bge-base-en-v1.5 (chosen)** | **73%** | **82%** | **17 ms** |
| multilingual MiniLM-L12 | 59% (but Hinglish 3/4) | | 6 ms |
| bge-small + MiniLM-L6 reranker | 73% | 82% | 155 ms |
| bge-small + jina-tiny reranker | 55% | 68% | 147 ms |
| bge-small + bge-reranker-base | 64% | 68% | 1,136 ms |

- "Asked as" phrasings raised the main set from 77% to 90% recall@3 but the held-out set shows ~60-73%: most of that gain was fitting the questions we'd seen.
- No reranker: the best gives what bge-base gives at 9x the latency.
- No speculative retrieval on partial transcripts: at 17 ms p95 there is nothing to hide. Research that does it ([Streaming RAG](https://arxiv.org/abs/2510.02044), [VoiceAgentRAG](https://arxiv.org/abs/2603.02206)) is solving 50-300 ms network vector searches.
- Threshold 0.55: 15/22 held-out policy questions get clauses; 1/4 ordinary turns ("yes, that's right") wrongly does. A miss makes the agent say the team will follow up, never a false statement.
- Small sets: the 22-question held-out set gives wide intervals (recall@5 18/22, 95% CI 61-93%), not the ±10 points first written here. A second held-out set of 74 questions and 110 ordinary voice turns (written 2026-12-01, never tuned on) gives recall@5 67/74 (91%, CI 82-95%). On it the 0.55 gate keeps 78% of questions and lets 21% of ordinary turns pull in clauses; gating on "meaning >= 0.65 or keyword score >= 3" keeps 82% at the same noise, but loses ground on the other two sets, all within the intervals, so the gate stays. Whole corpus in the prompt instead of retrieval: 12/21 policy-scenario runs passed vs 16/21 with retrieval, so retrieval stays (it also keeps the amount check tight).

## End to end (simulated borrowers, guarded agent, 3 runs each)

Five policy scenarios (why ₹5,000, foreclosure, questions not covered, EMI date change in Hinglish, complaint). Final full run: compliance 100% main / 96% held-out; policy scenarios 12/15 (foreclosure, change-date and complaint each failed once on outcome or the simulator hanging up during the read-back).

Found and fixed on the way:
- **Grounded but wrong.** "Why is it 5000?" was answered from the late-charge clause (2%/month) although Rahul is 3 days late and late charges start after 7. Every word was in a retrieved clause, so the amount check passed. No document search fixes this: it's about this account. Fix: the overdue breakdown in the account details.
- **Selective quoting.** For foreclosure, the agent quoted only "no charge in the last 3 months". Fix: the policy note says to give the rule with its conditions.
- **Filters vs. policy text.** Blocked sentences jumped from 4 to 34 per suite run: the policy itself says "raise a waiver request" (read as an offer) and "we never contact your employer" (read as a threat), and policy answers before verification used loan words. Fixes: waiver requests and plain negations are allowed (a condition such as "if you don't pay" or "don't make us" keeps it a threat); no retrieval before verification. Back to 4.
- **Bad test data.** The US account inherited the Indian overdue breakdown, and the agent said "4,500 dollars plus 5 dollars". The amount check caught it.
- **Escalations.** Escalation recall dropped (72% to 56-61%). Ablation on the six escalation scenarios: retrieval off 11/18, on 10/18, inside the noise; with retrieval off the same scenarios still fail. The earlier 72% was a good run. Leaving escalation to the model is the weak point; P11 moves it to code (input checks for hardship, fraud and "talk to a person", as P5 did for distress).

## Voice

Automated voice call (`voice/autocall.py policy`): "why 5000?" answered with the breakdown, foreclosure answered in full, promise read back and saved, nothing blocked.

## Open

- Hinglish retrieval is weak with English models (bge-base held-out Hinglish 3/4 on a tiny set); a multilingual model trades overall recall for it.
- The "Asked as" lines are hand-written; in production they'd come from real call transcripts (what borrowers actually said before a policy answer).
- No judge validation against human labels yet (also open from P5).
