# Results summary

What each phase measured, what broke, and what is still open. Details in each phase's file in this folder. Simulated borrowers unless noted; rates with 95% intervals where the sample allows.

| Phase | What was built | Headline result | What broke on the way |
|---|---|---|---|
| P2 Baseline | Eval harness: simulated borrower, 41 scenarios (now 43), code checks, LLM judge | A naive agent with rules only in its prompt passed ~1 in 5 scenarios; it verified a borrower's wife and told her his overdue amount | |
| P4 Voice | Pipecat pipeline, per-stage latency | Server-side p50 3.8 s (OpenAI STT/TTS) -> 2.3 s (Deepgram, Smart Turn 1.2 s fallback); first real phone call worked | Smart Turn judged finished answers unfinished; end_call didn't hang up; a misheard DOB failed verification |
| P5 Compliance | Rules in code: identity, tools, input and output checks | Compliance 22% -> 100% on the same scenarios; 15/15 adversarial runs compliant | |
| P6 Data | Promises in Postgres, outbox for side effects | 0 duplicate promises or links in every retry and crash test; one accepted duplicate SMS after a crash | A transaction left open froze every call in the process |
| P7 Workflows | One Temporal workflow per case | Worker killed with calls in progress: every journey finished, one call per case | |
| P8 Policy RAG | Hybrid search over the lender's documents, in process | recall@5 91% (CI 82-95%) on a 74-question held-out set, 17 ms p95; beat the whole corpus in the prompt (16/21 vs 12/21) | "Asked as" phrasings mostly fitted the questions already seen |
| P9 Memory | Facts from earlier calls as configured, checked fields | 71/75 main, 36/36 held-out; 0 sensitive details stored (8/96 without the checks) | |
| Hardening | Review of every phase against production systems | Final eval compliance 93/94 main, 29/30 held-out; 5 critical and 16 high findings fixed | Signed media streams, redaction, dial-time re-checks and more were missing |
| P10 Latency | Measurement on automated calls; filler; identity hold | Caller wait on tool turns 3.4 s -> 2.2 s; agent talking over a caller reading their DOB 11/12 calls -> 1/12; gpt-5.4-nano and -mini failed the rule written before their evals | The first filler delayed the answer by its own length, the second by 1.6 s; a broken test transport |
| P11 Guardrails | Model check on every sentence, overlapped with TTS; post-call audit; escalation routing and warm transfer | Violations blocked: code alone 6/24 held-out, code + model 24/24; real sentences wrongly blocked ~0.2-0.3%; +0.27 s p50; audit 91% of inserted violations, 75% of call-level problems, 0/30 clean calls flagged, and found a promise the scenario checks missed | gpt-4.1-mini as the checker wrongly flagged 10-15% of real sentences; a model block had no safe line (silence); escalations on live calls were never saved |
| P12 Observability | Traces with an allow-list, per-turn waits, SLO report | Pipecat's spans carried the DOB, PIN, prompt and replies; with the filter, none of 6 planted values reached the exporter, and a real call's 38 spans held none | |
| P13 Load and chaos | Load test with fake providers; fault switches | One process holds ~20 calls and stalls entirely past ~25-30; a 2.7 s freeze at call start fixed; dead TTS, slow or out-of-credit LLM, Postgres down, Temporal down and a killed worker all end safely | Calls hung silent when speech websockets dropped; 13 s of silence when the LLM was slow; the end-of-call record was lost when Postgres was down; a promised SMS nothing sent |
| P14 Releases | Release ID, gate, shadow replay, canary, rollback | The gate reproduces the P10/P11 verdicts; the same release agrees with itself on 83% of outcomes (the noise floor); a canary needs ~2,300 answered calls per release to see failures double from 1% | |

## Not met or not measured

- **Reply latency:** 2.1-2.2 s p50 against a 0.8 s target. The remaining time is the model, speech synthesis and network distance to US servers.
- **Server measurements:** per-core capacity without the test harness on the same machine, provider limits under concurrency, and the region move. A concurrent run with real providers from a laptop measured the home upload link instead.
- **The LLM judge** has not been checked against human labels (`evals/label_judge.py`).
- **A warm transfer on a real phone line** (needs a second phone as the team's number).
- **Dashboards and alerts** on the SLIs; the report is a script.
- **The simulator** refuses identity details in ~17-22% of runs, so some task failures are the test, not the agent.
