# Plan

4 weeks. One end-to-end flow working by the end of week 2, then deepen.

Every phase follows the same loop:

1. Problem and requirements for this component.
2. Design questions and options.
3. Prior art: how named production systems solve it (short targeted search).
4. Decide, write it in `DECISIONS.md`.
5. Build the smallest version that works.
6. Test: unit (mocks) + integration (real Postgres/Redis/Temporal in CI).
7. Measure. A phase is not done without a number.
8. Write up the result in `docs/results/`.

Exit criteria for every phase: runs on the real stack, tests pass in CI, its metric is recorded.

---

## Week 1: requirements, evals, architecture

### P0. Engagement and requirements (days 1–2)

Goal: know exactly what we are building and the numbers that size it.

Questions:
- Who is the client (size, products, India/US split) and who are the users (borrower, collections ops manager, compliance officer, human agent)?
- Which single business metric would they pay to move?
- Functional requirements for v1, and what is explicitly out of scope?
- Non-functional: latency SLO per turn, availability, compliance, data retention, cost per call ceiling.
- Estimates: accounts in delinquency, calls per day, peak calls per second, average call length. Concurrent calls by Little's Law (L = λ × W). Cost per call (telephony + STT + LLM + TTS).

Deliverables: `docs/engagement/brief.md`, `requirements.md`, `estimates.md`.
Measured: the estimates themselves, with assumptions stated.

### P1. Discovery and domain model (days 2–3)

Goal: the workflow, call types, compliance rules and data model.

Questions: What are the call types and their outcomes? Which conversations must stay human? What are the entities (account, borrower, contact, consent, interaction, promise-to-pay, case) and their states? Which rules apply where (TCPA/FCC 24-17, Reg F, FDCPA, RBI recovery directions, DPDP)?

Prior art: public collections workflows (Salient, Navana), CFPB Reg F text, RBI directions.
Deliverables: `docs/engagement/discovery.md` (workflow map, call taxonomy, compliance matrix, entity/state diagrams), interview requests sent to 2–3 practitioners.

### P2. Eval harness and naive baseline (days 3–5)

Goal: measure before building. A simulated borrower, a scenario suite, automatic checks, and baseline numbers from a deliberately simple agent.

Questions: What makes a call a success? Which checks are deterministic (disclosure said, promise fields valid) and which need an LLM judge (tone)? How do we keep the simulator consistent across runs? How do we validate the judge against human labels?

Prior art: tau-bench / tau-Voice, EVA-Bench, Sierra's simulation testing.
Build: text-mode first (cheap, fast), voice-mode later. Personas: cooperative, distressed, angry, disputing, wrong party, asks to stop calls.
Measured: baseline task success, compliance pass rate, promise extraction accuracy, judge agreement with human labels.
Status: done except judge agreement (labeling deferred; required before publishing numbers). Results: `docs/results/p2-baseline.md`.

### P3. Architecture (day 5)

Goal: the system design doc, driven by the P0 numbers.

Questions: Which parts are on the real-time path and which are async? Service boundaries: one process or several? Where does state live? What happens when each dependency is down?

Deliverables: `docs/engagement/design.md`, first `DECISIONS.md` entries (stack, voice framework, workflow engine, LLM selection method, deployment). Repo skeleton, CI with Postgres/Redis/Temporal service containers.
Status: done. No Redis (D-008); Temporal joins compose and CI in P7. Schema in `db/migrations/001_init.sql`.

---

## Week 2: core domain, first working flow

### P4. Voice skeleton and telephony

Goal: a phone number that connects to a streaming STT → LLM → TTS pipeline, with per-turn timing recorded from day one.
Questions: SIP trunk vs media streams? How do we detect answering machines on outbound calls? What do we measure per turn?
Measured: per-stage latency (STT final, LLM first token, TTS first byte), turn p50/p95.

### P5. Compliance engine

Goal: deterministic "may we call / say / offer this?" checks that the LLM cannot bypass. Every decision written to an audit log.
Questions: Rules in code or in data? Where is the check enforced (dialer, tool layer, both)? What does the system do when it cannot decide (fail closed)? How do we prove a call was compliant?
Prior art: Open Policy Agent, rules engines in lending, Reg F 7-in-7 implementations.
Measured: zero violations across the full scenario suite plus adversarial cases.
Status: done. Compliance 22% → 100% (main and held-out) in the final run; six automated voice calls compliant. Open: indirect distress phrasing needs a classifier (P11); "yes" to the promise read-back is judged by the model. Results: docs/results/p5-compliance.md.

### P6. Data layer and idempotency

Goal: Postgres schema for accounts, consents, interactions, promises, cases. No duplicate promises or payment links under retries.
Questions: Idempotency key design? How do we publish events without dual-write bugs? What needs a transaction?
Prior art: Stripe idempotency keys, transactional outbox (Debezium).
Measured: duplicate rate under retry and crash tests (target 0).
Status: done. Calls write attempts and promises to Postgres; the outbox worker sends one link per promise. Duplicates in tests: 0 promises, 0 extra links; a crash between send and mark sends a second SMS with the same link. Open: one pending promise per case (P7). Results: docs/results/p6-data-layer.md.

### P7. Durable workflows

Goal: each account's journey (reminder → promise → payment check → follow-up) as a durable workflow with quiet hours, retries and scheduling.
Questions: Why not cron plus a queue? What survives a worker crash? How do we pace a campaign so we don't exceed concurrency or provider limits?
Prior art: Temporal (Uber Cadence lineage), Netflix Conductor, AWS Step Functions.
Measured: workflow completion under worker kills, campaign throughput.
Status: done. Milestone met on a real call: the workflow dialed through Twilio, the call ended PTP, the promise was saved and a follow-up timer was set. 8 journey tests on time-skipping Temporal; kill -9 during calls: 120/120 journeys finished, 0 double calls. Results: docs/results/p7-workflows.md.

Milestone: a real outbound reminder call ends with a validated promise-to-pay in Postgres and a scheduled follow-up.

---

## Week 3: intelligence

### P8. RAG
Goal: hardship and policy answers with citations, inside a retrieval budget.
Questions: Corpus size and update rate? Hybrid or vector-only? Reranker worth its latency? Retrieve on interim transcripts?
Prior art: VoiceAgentRAG, Stream RAG, production hybrid search (Elasticsearch/BM25 + vectors).
Measured: recall@k vs p95 latency curve, faithfulness, cited-clause accuracy.
Status: done. Hybrid search in-process, 17 ms p95; held-out recall@5 82% (18/22, 95% CI 61-93%; 91% on a 74-question held-out set); rerankers measured and rejected (same recall, 9-60x latency); amount check for faithfulness. Results: docs/results/p8-policy-rag.md.

### P9. Memory
Goal: what the agent knows about a borrower across calls, without growing the prompt.
Questions: What is worth remembering? Write path (when, sync or async)? Read path (pre-dial load)? Compaction within a call? How do we evaluate recall?
Prior art: Zep/Graphiti, Mem0, Letta, LangMem.
Measured: memory recall accuracy, tokens in prompt, LLM first-token time at turn 2 vs turn 30, ablation across 2–3 designs.

Status: done. Fields are config (memory/fields.yaml), including a Fannie Mae-coded delinquency reason. Checked fields: 71/75 facts right on the main set, 36/36 with 3 wrong on held-out; 0 sensitive details and 0 facts from unverified speakers stored (free-text notes: 15/96 and 3/3). Memory adds ~55 tokens; calls run 5-11 turns, so no compaction. Results: docs/results/p9-memory.md.

### Hardening (between P9 and P10)
Goal: fix what a step-by-step review against production systems found (docs/reviews/production-review-2026-12.md).
Status: done for the fixable items. 5 critical and 16 high findings addressed in four batches, 211 tests, chaos test passed again, final eval compliance 99% main / 97% held-out with 95% intervals. Open items are mapped to P10-P14 in the review. Results: docs/results/hardening.md.

### P10. Latency
Goal: a measured latency budget and the optimizations that pay for themselves.
Questions: Where does time go today? Which optimizations are worth their cost (speculative retrieval, early generation, warm connections, smaller model)?
Measured: waterfall from baseline through each optimization at p50/p95, plus wasted-compute cost.
Status: first round done. Tool turns 3.4 s -> 2.2 s p50 (filler), the agent no longer talks over a caller reading their DOB/PIN (11/12 -> 1/12 calls), no smaller model passed the eval rule. Every turn is still over 1.5 s; the next lever is deployment region (P13). Results: docs/results/p10-latency.md, decision D-023.

### P11. Guardrails and escalation
Goal: no threats, no false statements, no offers outside policy; warm transfer to a human with a summary.
Questions: Which guardrails are deterministic and which are model-based? What triggers escalation? What does the human receive?
Prior art: OpenAI agent guide escalation triggers, Sierra guardrails.
Measured: guardrail catch rate on adversarial scenarios, false escalation rate.
Status: live guardrails done. Code + a gpt-4.1 check on every sentence, overlapped with speech: 53/53 and 24/24 held-out violations blocked (code alone 30%), ~0.2-0.3% of real sentences wrongly blocked, +0.27 s p50. Post-call audit on every call (91-92% of inserted violations, 75% of call-level problems, 0 false flags on clean calls; D-025). Escalations routed warm or cold with a code-built card, written at once, stopping the journey; warm transfer with whisper and fallback (D-026). Not yet: a warm transfer on a real phone line. Results: docs/results/p11-guardrails.md, D-024.

---

## Week 4: production and proof

### P12. Observability
Goal: trace every turn, measure caller-side latency, redact personal data, dashboards and SLOs.
Prior art: Pipecat/LiveKit OpenTelemetry tracing, OTel GenAI conventions.
Measured: SLO compliance, trace coverage, zero unredacted PII in traces (checked by test).
Status: done. Traces per call and turn with an allow-list (no content: tested with Pipecat's own attributes and on a real call), per-turn waits stored, three SLOs with error budgets in ops/slo.py. Dashboards and alerts move to P13. Results: docs/results/p12-observability.md, D-027.

### P13. Load and chaos tests
Goal: know the limits. A 10k-account campaign at rising concurrency; kill workers, slow providers, take Postgres/Redis/Temporal down.
Measured: max concurrent calls at p95 SLO, error rates, what broke, what we fixed.
Status: load and chaos done on one machine. One bot process holds ~20 calls and collapses past ~25-30 (GIL); fixed with admission control and a prewarm. Chaos: dead TTS, slow or out-of-credit LLM, Postgres down mid-call, Temporal down, worker kill -9: each now ends safely and is recorded. Not yet: provider limits and per-core capacity measured on a server (the region move). Results: docs/results/p13-load.md, D-028.

### P14. Release, results, handoff
Goal: versioned releases (code + prompts + model + knowledge base), a shadow-mode and canary rollout design, and the final package.
Deliverables: results report (honest numbers), runbooks, ROI estimate, demo video, write-up.

---

## Deferred after v1

Hinglish on 8 kHz phone audio, Indian phone numbers (KYC), multi-tenancy, durable voice sessions (crash recovery mid-call).

## Slip rule

If we fall behind, P13 and P14 move to week 5. Evals, compliance, memory and RAG are never cut.
Status: releases, gate, shadow replay, canary and rollback done (D-029, docs/results/p14-release.md, docs/runbooks/release.md). Not yet: server deployment and the final package.
