# Decisions

One entry per decision. Newest at the bottom.

Format:

```
## D-NNN: title (date)
Chose:
Rejected:
Why:
Cost:
How we reduce the cost:
```

## D-001: Domain and workflow (2026-11-24)
Chose: loan servicing and collections for a consumer/auto lender in India and the US, framed as borrower-friendly servicing.
Rejected: healthcare payer calls (US-only market, demo limited to a simulator since we cannot legitimately call real payers), freight carrier sales (dominated by HappyRobot, no India demand), insurance FNOL and recruiting (no verified demand).
Why: verified buyers in both India (Navana, GreyLabs) and the US (Salient); compliance rules can be enforced in code; anyone can call a live demo number.
Cost: less technical depth than payer calls (no IVR navigation, no long holds); ethical risk if it reads as an aggressive collections bot.
How we reduce the cost: add depth through durable workflows, memory and compliance; later add Hinglish on phone audio; keep the framing and guardrails borrower-friendly.

## D-002: Client is an Indian lender; US is a second rule set (2026-11-24)
Chose: model one client, YK Finance, a mid-size Indian NBFC. Support US lenders through a second compliance rule set (TCPA consent, Reg F limits, FDCPA disclosures) loaded as configuration and tested in evals.
Rejected: one lender running collections in both India and the US.
Why: a single mid-size lender operating both markets is unrealistic, and a believable client makes the engagement credible.
Cost: no modelled US client, so the US story is weaker in demos.
How we reduce the cost: jurisdiction is configuration in the compliance engine; the eval suite runs both rule sets.

## D-003: Compliance engine fails closed; safety-critical state lives with it (2026-11-24)
Chose: if the compliance engine cannot decide, no call is made. Consent, stop-contact flags and contact counts are stored in the compliance engine's own store, not in agent memory.
Rejected: failing open to protect the 48-hour SLA.
Why: a wrong allow (calling outside hours, calling someone who asked us to stop) is illegal and cannot be undone. A wrong deny only delays a call, and the 48-hour window absorbs short delays.
Cost: a compliance-engine outage stops all outbound calling.
How we reduce the cost: keep the engine small and highly available; outbound work queues during outages and catches up; optional components (memory, RAG, telemetry) fail open so they never block calls.

## D-004: Identity verification on calls (2026-11-25)
Chose: registered phone number plus two spoken knowledge factors (DOB, PIN code, last 4 of loan number), checked by a code tool the LLM cannot see into; max 2 tries; OTP added for inbound calls; actions tiered by verification level.
Rejected: voice biometrics (cloned voices defeat it, needs enrollment); OTP on outbound calls (we already dialed the registered phone, so it repeats the possession factor); asking only for the loan number (most borrowers don't know it).
Why: matches common bank and collector practice, and keeps secrets out of the model's context.
Cost: a household member with the phone and the borrower's details can pass. STT errors on spoken numbers cause false failures.
How we reduce the cost: verified callers can only see the amount due and pay or promise, never change contact details; normalize spoken dates and numbers; measure false-fail rate in evals.

## D-005: Promise-to-pay rules enforced in a tool, not the prompt (2026-11-25)
Chose: `create_promise(amount, dates, method)` validates against client policy (amount limits, max 7 days, before 31 DPD, max 2 instalments) and is called only after the borrower confirms a read-back. Kept/broken decided by payment records plus a 2-day grace period.
Rejected: letting the prompt enforce policy (the model can be talked into "next month"); requiring a time of day (adds friction, payments post in batches anyway).
Why: a promise outside policy is a false commitment the lender can't honour or track. Collections platforms such as FICO Debt Manager store PTPs as structured records with amount, date, tolerance and kept/broken status.
Cost: strict rules turn some borrowers away; a rejected promise mid-call adds a turn.
How we reduce the cost: limits are client config; out-of-policy requests go to partial payment or hardship instead of a dead end; measure PTP rate and kept rate per rule change.

## D-006: US rule set follows FDCPA/Reg F even for lenders collecting their own loans (2026-11-25)
Chose: the US profile applies FDCPA and Reg F limits (7-in-7, conduct rules) plus TCPA, whether the client is a lender or a collection agency.
Rejected: applying only TCPA for original creditors.
Why: FDCPA covers third-party collectors, not lenders collecting their own debts, but state laws (e.g. California's Rosenthal Act) extend similar rules to lenders, and agencies are a large share of buyers. One stricter profile is simpler and safe for both.
Cost: fewer attempts allowed than some lenders would use.
How we reduce the cost: frequency limits are config; a lender-only profile can relax them after legal review.

## D-007: Simulator consistency through scripts, pinning and repeated runs (2026-11-25)
Chose: scripted scenarios (hidden facts, reveal and accept rules), pinned model and prompt versions, simulator fidelity checks, k = 3 runs per scenario, a measured noise floor, and fixed-history tests for exact regressions. Judge at temperature 0; simulator at a moderate temperature for varied wording.
Rejected: relying on temperature 0 for reproducibility.
Why: temperature 0 is not deterministic in practice (GPU batching and floating-point order, per Thinking Machines' 2025 analysis; provider model updates), and even a deterministic simulator diverges as soon as the agent's reply changes. Real borrowers also vary, so some variety is wanted.
Cost: 3x eval runs; fidelity checks add judge calls.
How we reduce the cost: text mode with a cheap model for the simulator; run the full k = 3 suite only before merges, a single pass during development.

## D-008: Three process types from one codebase; compliance as a library; no Redis in v1 (2026-11-25)
Chose: voice workers, workflow workers and an API, built from one codebase and image. Compliance runs in-process as a library over its own Postgres schema. Postgres and Temporal are the only stateful infrastructure.
Rejected: one process for everything (a voice CPU spike or crash would stall workflows and webhooks; inbound and outbound load could not scale separately); a microservice per domain (compliance, promises, memory) — network hops on the hot path and more failure points for a one-person team; Redis for now.
Why: the three parts scale on different signals (concurrent calls, backlog, requests) and must fail independently. OPA is commonly embedded as a library or sidecar for the same latency reason.
Cost: a bug in the shared library ships to all three processes; Postgres is a single dependency for compliance.
How we reduce the cost: one test suite and CI for the whole codebase; managed Postgres with failover in production; compliance fails closed when Postgres is unreachable.

## D-009: Pipecat as the voice framework (2026-11-25)
Chose: Pipecat (open-source Python) for the voice worker.
Rejected: LiveKit Agents (strong, with built-in worker dispatch, but needs a LiveKit server as one more stateful piece of infrastructure, or LiveKit Cloud); writing our own pipeline (interruptions, voice activity detection and turn-taking are the hard parts and would take most of the 4 weeks).
Why: the team already knows it, which matters in a 4-week plan; its pipeline of processors lets us insert our own steps (compliance checks, timing) between STT, LLM and TTS; it ships telephony integrations (Twilio, Plivo and others) and OpenTelemetry tracing.
Cost: no built-in dispatch of calls to workers (Pipecat Cloud sells that).
How we reduce the cost: a simple dispatch path (the telephony provider connects each call's audio to a voice worker behind a load balancer); most of the value is in the system around the framework, so the framework stays replaceable.

## D-010: Cascaded voice pipeline, not speech-to-speech (2026-11-25)
Chose: STT → LLM → TTS with text in the middle.
Rejected: a speech-to-speech model (e.g. OpenAI's realtime models) that takes audio in and returns audio.
Why: we need to check every reply before it is spoken (compliance, disclosures before verification), enforce tool rules in code, keep exact transcripts for audit, and measure each stage. Speech-to-speech hides the text and the stages.
Cost: higher latency (three stages, each with network time) and less natural prosody.
How we reduce the cost: streaming at every stage (partial transcripts, streamed tokens, streamed audio), warm connections, pre-synthesized fixed phrases; measured in P10.

## D-011: Demo telephony on Twilio with a US number; production India path documented (2026-11-25)
Chose: Twilio with a US number for the demo (calls to and from the developer's verified phone), plus a browser call option so anyone can try it free. The voice worker uses Pipecat's telephony serializers, so the provider is swappable.
Rejected: Indian numbers for the demo. Twilio allows outbound calls to India only from non-Indian numbers; Indian providers (Exotel, Plivo) need business KYC; RBI-regulated lenders must make service calls from 1600-series numbers (TRAI).
Why: an individual developer cannot get a compliant Indian number, and the demo must be callable.
Cost: the demo does not show India-specific telephony (Indian caller ID, 1600 series, local latency).
How we reduce the cost: document the production path (Exotel or Plivo with a 1600-series number); keep the dial call behind one small function.

## D-012: Models are provisional; chosen by evals and latency measurements (2026-11-25)
Chose: Deepgram (STT), gpt-4.1-mini (LLM), Cartesia (TTS) as starting points, with OpenAI STT/TTS and a second LLM provider as backups. Final choices come from the eval suite plus P4 latency numbers: the cheapest option that meets the quality and latency targets.
Rejected: picking by reputation or benchmarks published by vendors; reasoning models on the live turn (they think before the first token, adding latency).
Why: model choice is a cost/quality/latency trade-off that only our own measurements can settle.
Cost: two extra vendor accounts; re-running evals per candidate.
How we reduce the cost: free tiers for Deepgram and Cartesia; text-mode evals cost cents per run.

## D-013: Run locally with Docker Compose; one VM in a Mumbai region when hosting (2026-11-25)
Update (same day): no VM yet. Everything runs locally in Docker Compose until we host the demo.
Chose: a single VM (~$25–50/month) running Postgres, Temporal, the three app processes and Caddy (HTTPS, needed for telephony webhooks and audio streams). Local development uses a tunnel to expose the laptop.
Rejected: Kubernetes or a managed container platform for v1.
Why: fits the budget and the timeline; the design (stateless processes, separate process types) already allows scaling out later.
Cost: no autoscaling and a single point of failure; claims about 200 concurrent sessions are extrapolated from a one-worker load test.
How we reduce the cost: say so plainly in the results; document what a multi-node deployment would change.

## D-014: Deepgram for both speech-to-text and text-to-speech (2026-11-26)
Chose: Deepgram streaming STT (Nova-3) and Deepgram TTS (Aura-2) as the first low-latency stack, replacing the provisional Cartesia pick in D-012. OpenAI STT/TTS stay as the backup stack. The stack is a config switch (`VOICE_STACK`), so stacks are compared on the same agent.
Rejected: OpenAI STT/TTS as the main stack (run 1: TTS 968 ms and transcription 691 ms at p50); two vendors for STT and TTS for now.
Why: one vendor, one key and one contract; both services stream over WebSockets with low time to first result.
Cost: STT and TTS fail together if Deepgram is down (correlated failure); Aura voices may sound less natural than Cartesia or ElevenLabs; Hindi TTS support to be checked.
How we reduce the cost: OpenAI as the fallback stack; measure Cartesia against Aura before calling it final.

## D-015: Turn detection: Smart Turn v3 with a 1.2 s fallback, interruptions need 2 words (2026-11-26)
Chose: Silero VAD + Smart Turn v3 with the silence fallback cut from 3 s to 1.2 s; the bot can be interrupted only after the user says 2 transcribed words while it speaks.
Rejected for now: Pipecat's 3 s fallback (a missed end of turn cost ~2.8 s; Smart Turn missed often on Indian-accented English); Deepgram Flux end-of-turn (kept as an option: ~850 ms turn-end cost at p50 in a 3-turn test, too few turns to rank it); an LLM judging turn completion (adds an LLM call to every turn while the LLM is already the slowest stage).
Why: measured p50 fell from 3.55 s to 2.27 s with no cut-ins in the test call. Two-word interruptions stopped the bot interrupting itself on speaker echo (VAD fired on its own voice).
Cost: a borrower who pauses longer than 1.2 s mid-sentence may be cut off; one-word interruptions ("stop") while the bot talks are ignored; all samples are small (3–10 turns).
How we reduce the cost: track the cut-in rate on every call; re-run the comparison with automated voice tests and many turns; handle "stop"-type words as a special case if they get missed.

## D-016: Compliance as deterministic checks at seven checkpoints (2026-11-26)
Chose: one compliance library of plain functions (no model) that returns the broken rules for a dial, a tool call or a sentence. It is called before every dial, inside every tool, and on every sentence before TTS. Loan details reach the model only after `verify_identity` succeeds. A blocked sentence is replaced by a fixed safe line, the model is told, and the block is logged and counted.
Rejected: rules in the prompt only (the naive agent leaked loan details in baseline evals); an LLM supervisor on every sentence (adds 300 ms+ to each turn, and a model can be argued with); regenerating a blocked reply (another 0.6–1.7 s of silence, and it can fail again).
Why: the same split production systems use. OpenAI's Agents SDK has input, tool and output guardrails; NVIDIA NeMo Guardrails has input, dialog, execution and output rails; Sierra withholds account tools until the customer is authenticated and adds supervisors for fuzzy cases. Collections dialers enforce contact limits before the dial.
Cost: regexes miss paraphrased threats and are fooled by negation ("no problem, I'll waive it"); the fixed safe line can sound scripted; blocking loan words before verification can make the agent sound evasive with a real borrower who hasn't verified yet.
How we reduce the cost: the eval judge checks tone and paraphrases after each run; adversarial eval scenarios target each rule; blocks are counted per run, so a filter hiding a bad model shows up in the numbers.
Update (same day, after evals): added the input checkpoint (distress and stop phrases), a distress state that blocks money talk, and a support line spoken by code at the end of a distress call, because the model skipped it when asked. Result: compliance 22% → 99% (main), 0 code-check violations in 99 runs, 15/15 adversarial runs compliant; one distress run missed by the keyword check (docs/results/p5-compliance.md).
Update (voice tests): automated voice calls found failures text evals can't see. Added: incomplete identity answers don't count as attempts and PIN pieces are joined in code; Deepgram numerals and keyterms; goodbye spoken by code; no LLM rerun after end_call; `create_promise` needs `borrower_confirmed`. Cost: the stricter read-back lowered measured promise accuracy (70% → 54%) when the simulator hangs up while agreeing.
Update (closing P5): `borrower_confirmed` was set to true without a read-back in 3 of 3 voice calls, so it is gone. `create_promise` is now two steps in code: the first call returns a read-back sentence and records nothing; the same promise is recorded only on a later call, after the caller has spoken. The model still judges whether that reply was a yes. Code speaks the read-back itself and ends the model's turn (the model skipped or doubled it otherwise), and `end_call` with PTP is refused unless a promise was recorded. The rule against reading the DOB or PIN aloud now allows repeating a value the caller said earlier in the call: the guarded agent never sees the stored values, so an echo reveals nothing, and blocking it stalled verification. A stored value the caller didn't say is still blocked, including digit-by-digit forms.

## D-017: LLM failure on a live call: fixed apology and SYSTEM_FAILURE (2026-11-27)
Chose: a 4 s timeout per LLM attempt, one retry on timeout (Pipecat), one SDK retry on errors, then code speaks "I'm sorry, I'm having a technical problem on my side. We'll call you back later. Goodbye." and ends the call as SYSTEM_FAILURE.
Rejected for now: a backup LLM provider (design §4 plans it; needs a second provider wired and evaluated with the same evals); a filler line while waiting (useful once the retry is to a different provider).
Why: in the first live test the OpenAI account ran out of credits and the bot went silent. Silence on a phone call is the worst failure: the borrower hears nothing and doesn't know what happened. The OpenAI SDK's defaults wait up to 600 s and retry twice.
Cost: an LLM outage ends every live call; up to ~9 s of silence before the apology (two 4 s attempts); a slow but working response over 4 s is cut off.
How we reduce the cost: the backup provider; SYSTEM_FAILURE outcomes get a callback from the workflow (P7) and are counted per hour so an outage pages someone (P12).

## D-018: Idempotent promises and an outbox for side effects (2026-11-27)
Chose: the promise key is a hash of attempt_id, instalments and method, with a UNIQUE constraint and `INSERT ... ON CONFLICT DO NOTHING`. The promise, its payment-link SMS job (outbox row), the case state change and its event commit in one transaction. A worker runs outbox jobs in the order "side effect, then mark done", with exponential backoff and full jitter, and marks a job dead after 5 tries. The payment link uses the promise ID as its gateway reference, so it is created once and a repeated SMS carries the same link.
Rejected: a random UUID per tool call (each retry, or the model asking twice, brings a new key, so duplicates get through); sending the SMS inside the call (a dual write: the promise can commit while the SMS fails, or the reverse); "mark done, then send" (a crash loses the SMS: the borrower never gets the link); a message broker (Kafka or SQS) for side effects (one more system to run; Postgres already holds the transaction).
Why: retries are certain (network drops, worker restarts, the model calling a tool twice), so every write and side effect must be safe to repeat. Same pattern as Stripe idempotency keys and the transactional outbox (Debezium reads it from the database log instead of polling).
Cost: a crash between sending and marking sends a second SMS; two identical promises in one call are merged into one; the worker polls every 2 s; a job holds a row lock while it calls the provider.
How we reduce the cost: the duplicate SMS carries the same link, so it can't cause a double payment; dead jobs are alerted on (P12); Temporal activities replace the polling loop in P7.
Update (calls write to Postgres): connections are autocommit with a 2 s statement timeout and 1 s lock timeout. The voice bot calls Postgres synchronously from its event loop, and a lock wait froze every call in the process during testing. A failed save is never confirmed: code tells the borrower we'll send a message and ends the call as SYSTEM_FAILURE. Integration tests use their own database.

## D-019: One durable workflow per case, on Temporal; dials paced by one queue (2026-11-30)
Chose: each collection case runs as a Temporal workflow (`case-<id>`): dial gate → dial → act on the outcome → wait (retry gap, callback time, or promise date) → check the promise → close, follow up or stop. The workflow only decides; activities do the work (gate, dial, check promise, set state) and are retried by Temporal, so each is idempotent: a dial carries a key per round (`case-12-call-3`), writes its attempt row before dialing, and on a retry looks the call up instead of dialing again. All dials go through one task queue whose worker runs at most N at once (N = the smallest of provider channels and voice workers). A payment can end the wait early through a signal.
Rejected: cron plus a "next action" column per case (every step, retry and crash recovery hand-written, and overlapping runs dial twice); a queue alone (SQS or Redis) (no timers of weeks, no record of which step finished); writing our own state machine in Postgres (Temporal's history is that state machine, already tested at Uber and Stripe scale).
Why: the journey spans days (promise date, then follow-up), servers restart, and nothing may be forgotten or done twice. Temporal records each finished step, so a restarted worker continues where the last one stopped and skips finished steps.
Cost: one more stateful system to run (Temporal server, on our Postgres); workflow code must be deterministic (no clocks, random or I/O in workflow code; those go in activities); activities run at least once, so every one must be safe to repeat.
How we reduce the cost: Temporal runs in Docker Compose next to Postgres; the workflow is small and tested with Temporal's time-skipping test server (days pass in seconds); every activity has a retry test.
Capacity: with 50 provider channels and 62.5 s per attempt, Little's Law gives 0.8 dials/s, about 31,700 per calling day; the peak day needs ~65,700. More channels (or a second provider) are a business decision; the code enforces whatever N is and orders the queue.

## D-020: Policy answers by hybrid retrieval inside the voice process, on every verified turn (2026-11-30)
Chose: the lender's policies as clause-per-heading Markdown; BM25 plus a local embedding model (bge-base-en-v1.5 via ONNX) merged by Reciprocal Rank Fusion, in memory; run on every borrower turn after verification; top 5 clauses in one context slot replaced each turn, gated by a similarity threshold; every money amount or rate the agent says must appear in the account, the retrieved clauses or the caller's words.
Rejected: a vector database service (50-300 ms per query over the network for a corpus of 24 clauses; local search is 17 ms p95); an LLM `lookup_policy` tool (an extra LLM round trip, 400-700 ms, on every policy turn); LLM query rewriting (ElevenLabs measured it as 80% of their RAG time; we join the previous turn instead); a cross-encoder reranker (same held-out recall as bge-base at 9x the latency); speculative retrieval on partial transcripts (nothing to hide at 17 ms); retrieval before verification (policy talk discloses the loan to a third party).
Why: production voice platforms run retrieval inside the turn pipeline rather than as a tool (ElevenLabs, LiveKit's on_user_turn_completed pattern) and keep chunks few (Retell: 3 by default, 5 max). The voice budget is milliseconds, so the choices were measured on recall@k against p95 latency (docs/results/p8-policy-rag.md).
Cost: held-out recall@5 is 82%, so some questions get no clause and the agent defers to the team; ~250 tokens per policy turn; a 210 MB model in every voice worker; the amount check can't catch a grounded-but-wrong answer (a real clause applied to the wrong account).
How we reduce the cost: account-specific facts (the overdue breakdown) come from the loan system, not documents; "Asked as" phrasings to be mined from real transcripts; the held-out set is rerun on every corpus change; misses fail safe ("I'll ask the team").

## D-021: Borrower memory as checked fields, extracted after the call (2026-12-01)
Chose: fields defined in config (`memory/fields.yaml`: type, instruction, allowed values, who sees it, retention, whether the quote is kept), checked at startup; today salary_day, avoid_time, payment_method and delinquency_reason (Fannie Mae F-1-21 codes, reports only, code without the words), stored in a `borrower_fact` table. After a verified call, an outbox job asks an LLM (structured output) for facts with the borrower's exact words; code keeps a fact only if the value is allowed and the quote is in the borrower's own turns, and the latest statement wins. A new statement supersedes the old row. Retention per field (salary_day 180 days, payment_method 365); avoid_time and stop-contact become compliance contact rules that never expire on their own. Memory is read when the call connects and reaches the model only in the verify_identity result.
Rejected: fields hard-coded in code and a database CHECK (every new field a deploy and a migration); free-text notes written by an LLM (Mem0-style): stored sensitive details in 15 of 96 calls and facts from a wife or brother in 3 of 3; a `remember` tool during the call (a mid-turn LLM round trip, and saves "the 12th" before "no, the 15th"); copying account data into memory (a second copy of what the loan system owns goes stale); age-based "ask again" tiers (no production precedent found).
Why: post-call extraction into typed fields is what Retell (post-call extraction) and ElevenLabs (data collection) ship; grounding each value in the source text is what LangExtract does; superseding instead of deleting is Zep/Graphiti's model. A call time the borrower gave is a legal notice under Reg F 1006.6(b)(1)(i), so it belongs with the compliance rules. Measured in docs/results/p9-memory.md.
Cost: one LLM call per verified call (~1k tokens); a held-out error rate on one-off vs lasting payment preference; transcripts are now stored on the attempt row (personal data, redaction comes in P12).
How we reduce the cost: the extractor runs off the call path in the outbox worker; wrong facts are low harm by design (a field can only suggest a date or a channel, never an amount); quotes have long numbers masked; a purge job enforces retention and `forget` handles erasure.
