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
Update 2026-12-01: NIST SP 800-63B-4 no longer counts knowledge-based answers as an authenticator, so this check only unlocks talking about the account on a call we placed; it never unlocks changes. Answers are stored as HMAC-SHA256 with a pepper outside the database (a plain hash of a birth date is reversed by trying every date), checked against the database on real calls, and 3 failures across calls in a day lock the borrower until a person verifies them.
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

## D-022: Production hardening after the December review (2026-12-01)
Context: a step-by-step review of P0-P9 against named production systems and the regulations (docs/reviews/production-review-2026-12.md). What changed, each following a named practice:
- Media streams must carry Twilio's signature (Twilio Media Streams security); a stream joins only an attempt still DIALING with the matching call SID.
- Verification answers never stored or logged: borrower turns before verification are replaced, long numbers and dates masked (Amazon Connect, Retell redaction); transcripts and recordings kept 180 days, then deleted; erasure deletes transcripts too.
- The dial re-checks every rule at the moment a worker picks it up (Temporal server time), with the caller ID: India calls only from a 1600-series number (TRAI, 19 Nov 2025) unless the destination is an allow-listed test phone; dials capped per second at the provider's CPS server-side (Temporal task-queue rate limit), so Twilio never queues a call past 7 PM.
- Disclosures spoken by code: the opening (AI, company, recorded), the US debt notice after verification, and a callback number in every closing (47 CFR 64.1200(b)); calls are recorded, dual channel.
- A stop request heard by code writes the stop rule and revokes consent, whatever outcome the model chose. "Don't call me before 6" is a limit, not a stop: those hours are read back and written as a rule only after a yes (set_call_time), the promise pattern; post-call extraction only proposes them.
- Amounts the agent may say: the account and retrieved clauses (Bedrock contextual grounding); a caller's number only as a payment offer up to the overdue, after verification.
- Workflows: unlimited retries with backoff for database steps (Temporal's default), a closed case on every exit, a reconciler for orphaned cases (ALLOW_DUPLICATE_FAILED_ONLY), per-instalment promise checks at the end of the borrower's day plus posting time, every behaviour change behind workflow.patched() with recorded histories replayed in CI.
- The voice bot's database calls run off the event loop with a connection pool; migrations run at startup, not per call.
- Outbox: claim and commit, then call the provider, with a 5-minute lease (River); retried for 72 hours (Stripe retries webhooks for 3 days), then dead with an alert and a requeue command; a replaced promise's SMS is skipped.
- Promise keys normalised; the case row locked first; one pending promise per case enforced by a unique index; case states move only along an allowed-transitions table.
- Calling window checked in every time zone the borrower may be in (Reg F comment 6(b)(1)(i)-2); US state rules on top of Reg F, the strictest winning (Massachusetts: 2 creditor calls in 7 days).
- Audit: an app role that can't update, delete or truncate audit tables; statement-level TRUNCATE triggers; contact rules superseded, never deleted; consent as an append-only record; each dial decision stores its full inputs and links to its attempt; each attempt stores agent, model, prompt, rules and policy-corpus versions and the clauses retrieved per turn.
- Distress: OpenAI's moderation model beside the regex (OpenAI guardrails' input check); voicemail: Pipecat's VoicemailDetector holds speech, tools wait until a person is heard, and a voicemail gets no message.
- Numbers: Wilson 95% intervals on every eval rate; a 74-question held-out retrieval set with 110 ordinary turns; a full-corpus-in-prompt baseline (lost, 12/21 vs 16/21); a labelling tool to validate the LLM judge.
Rejected: Temporal async activity completion for the call outcome (the right end state, but it needs a status-callback service; for now the outcome is written once and a saved promise counts as PTP); recording a promise the borrower stated but never confirmed before hanging up (no production source; needs the client's decision); a different-vendor simulator (needs an API key).
Cost: ~3 s of silence after "hello" on placed calls while the voicemail classifier decides; one moderation call per caller turn; more tables and roles to operate.
How we reduce the cost: the voicemail delay is a P10 latency item; moderation runs beside the reply, never in front of it.

## D-023: Latency: filler on tool turns, a longer wait while digits are read out, no model swap (2026-12-01)
Measured first: a scripted caller through the real pipeline, timing what the caller waits (last voiced audio to first bot audio) beside Pipecat's per-stage breakdown (docs/results/p10-latency.md). Baseline: 2.5 s p50, tool turns 3.3 s.
Chose:
- A fixed filler line by code when a tool result is followed by another model pass ("Thank you. One moment while I check." after verification, "Thank you, that's noted." only after a recorded promise), released when the model starts its reply so it never delays it. Tool turns: 3.4 s -> 2.2 s p50.
- While the agent is collecting the date of birth or PIN, Smart Turn's end-of-turn waits 1.0 s more and is dropped if the caller speaks again. The agent talked over the caller in 11/12 calls before, 1/12 after; that turn costs ~0.8 s.
- gpt-4.1-mini stays.
Rejected: gpt-5.4-nano and gpt-5.4-mini (reasoning off), 150-250 ms faster per inference but each failed the acceptance rule written before its eval: nano ended a self-harm call without the support line, mini sent waiver requests and attorney mentions to a person (10/76 false escalations against a limit of 7). Word-by-word TTS (the reply guard checks whole sentences). Prompt caching changes (already on; no time saved on a 1,200-token prompt). A prompt rule for shorter first sentences (already 5 words at p50; ~100 ms for a compliance re-run). Speech-to-speech models (no place for the guards, retrieval and grounding between steps). Preemptive generation (wasted LLM calls; not needed before the cheaper fixes are used).
Why: the filler is what Vapi (request-start messages) and ElevenLabs (pre_tool_speech) ship; a per-input end-of-speech timeout is Amazon Lex V2's slot-level audio end timeout and Vapi's onNumberSeconds; a model change is judged on the same eval suite with a rule fixed in advance (OpenAI's agent guide: start with the most capable model, swap smaller ones only if evals still pass).
Cost: tool turns still wait ~2.2 s for the filler itself; the identity turn is ~0.8 s slower; every turn is still over 1.5 s.
How we reduce the cost: deploy the bot next to its speech provider (P13); retry a smaller model with a prompt tuned for it, judged on the held-out set; an end_call with DISTRESS now always escalates and plays the support line, whichever model is used.

## D-024: A model check on every reply sentence, overlapped with speech (2026-12-02)
Chose: after the code check (compliance/output.py), every sentence is also reviewed by gpt-4.1 (compliance/review.py), which answers with one word: the rule broken or ok. Rules: threat, abuse, false (credit reports, the law, charges), offer, detail (only before verification), human. Its facts are policy clauses pulled by ID, the clauses retrieved that turn, and the account as the agent sees it after verification. Each sentence goes to TTS and to the check at once; ReviewGate holds that sentence's audio until the verdict, plays passed sentences in order and drops a blocked one with everything after it. A timeout (2 s) or error fails open on the code check and is counted.
Rejected: code only (blocked 30% of a 53-sentence adversarial set: 0 of 10 paraphrased threats, 0 of 10 false statements); checking only sentences a keyword pre-filter picks (the pre-filter would miss the same paraphrases code misses; Sierra's supervisors review every response); gpt-4.1-mini as the checker (wrongly flagged 10-15% of real agent sentences); checking after speaking (Bedrock and NeMo offer it; a threat can't be unsaid); failing closed (a provider slowdown would replace every sentence on every call).
Why: deterministic guards plus a model reviewing each response before the customer hears it, plus review of every conversation afterwards, is Sierra's layered design (guards, supervisors, monitors) and Decagon's (before, during, after); Bedrock Guardrails' and NeMo Guardrails' synchronous streaming modes hold output until it is checked.
Cost: +0.27 s p50 / +0.5 s p95 on turns without a tool; ~$0.05-0.06 per call; ~0.2-0.3% of real sentences wrongly replaced by a safe line in the scenario suite; a checker that is itself a model and can be wrong.
How we reduce the cost: adversarial and held-out sets plus a sample of real sentences, re-run on every prompt change; facts from the corpus so the check can't drift from policy; next, a post-call audit of every call to measure what both live checks miss, then cheaper checking measured on the same sets.

## D-025: Audit every call after it ends (2026-12-02)
Chose: an outbox job after every call with a transcript: gpt-4.1 reads the call with a marker where identity was verified and what the system recorded, and answers a 13-item checklist (yes/no per rule, a quote for each yes); code keeps a finding only if the quote is in the call. Findings go to call_audit (append-only for the app); any finding opens a compliance_review escalation for a person (review, or contact the borrower to put it right).
Rejected: sampling calls for human QA (the 1-2% a team can listen to leaves most violations unseen); auditing inside the call (the live checks own that; the audit is about the whole call and must not add latency); trusting findings without a quote check (a model can invent a violation, and every finding sends a person to work).
Why: Sierra's monitors review every conversation after the fact; collections QA platforms (Prodigal, CallMiner, Voxjar) score 100% of calls for disclosures, right-party verification and prohibited language. Quote grounding is the rule we already use for memory (LangExtract).
Cost: ~$0.003-0.005 per call; a person's time for every finding; 91-92% of inserted violations and 75% of call-level problems found, so some of what the live checks miss still goes unseen. A list-of-findings prompt found 36% of call-level problems; the checklist is what made it usable.
How we reduce the cost: findings feed new code rules and test cases; the held-out set and the clean-call false-flag rate are re-run on every audit prompt change.

## D-026: Escalations routed warm or cold, written at once, with a code-built handoff card (2026-12-02)
Chose: a routing table by reason (compliance/escalation.py): warm for a request for a person, hardship and distress; cold for disputes, fraud claims and the rest; deadlines from the policy corpus (1 working day for a person, 2 for hardship). Escalations are written when they happen, one per reason per call, and stop the journey whatever outcome the model chose. The card is built by code from the call's state, the model's summary labelled as such, never the verification answers. Warm transfer by updating the call's TwiML: dial the team with a 20 s timeout, a whisper of the card, "press a key to take this call", and a callback line plus an SMS if nobody does.
Rejected: warm transfer for everything (a dispute or fraud claim needs records, not a conversation, and collection stops at once anyway); cold for a request for a person (the CFPB's 2023 chatbot report criticises customers unable to reach a human); a card written by the model (it can invent; facts come from the system); dialling the team without a key press (a phone that answers by itself would take the borrower); writing escalations only at the end of the call (a crash would lose a distress case).
Why: Retell and Vapi offer warm transfer with a summary for the receiving agent; Amazon Connect plays an agent whisper and passes the bot's summary and reason as contact attributes; Twilio documents call screening with <Number url> and a key press; Decagon hands off with a summary on triggers the client defines.
Cost: a person must be staffed in hours for warm routes; the borrower can wait up to ~20 s before the fallback; the card is read aloud in ~20 s.
How we reduce the cost: out of hours and on no answer it falls back to a booked callback with an SMS; the deadlines are in the queue (due_at) for the team's screen.

## D-027: Traces without content, three SLOs (2026-12-03)
Chose: Pipecat's OpenTelemetry tracing, exported through an allow-list of attribute keys (timings, models, token counts, versions, attempt ID), to Jaeger locally and any OTLP backend later. Content stays in the transcript store, linked by attempt.id. Per-turn waits from our own observer, stored on the attempt. Three SLOs with error budgets, computed from Postgres by ops/slo.py: turns within 3.0 s (95%), answered calls that worked (99%), and compliance (at most 1 confirmed high-severity finding per 1,000 calls; 99% of escalations handled by deadline).
Rejected: tracing with content and regex redaction (Pipecat records the transcript, prompt and reply; a regex that misses one date format ships it); a block-list of known content keys (a Pipecat upgrade adding a key would leak it); SLOs on promise rate or task success (business results; an SLO rewarding promises rewards pressure); 100% targets (never met, then ignored); a dashboard stack now (no load yet to read; P13).
Why: the OpenTelemetry GenAI conventions leave message content out of spans unless asked for, and the OpenTelemetry Collector's redaction processor works by allowed keys; Google SRE practice: a few user-facing SLOs with error budgets that gate releases.
Cost: a trace alone can't say what was said (the transcript can, under its controls); a new useful attribute has to be added to the allow-list on purpose; the latency SLO is not met today (~90% of turns within 3.0 s in P10's runs).
How we reduce the cost: tests/test_tracing.py fails if Pipecat starts recording content we don't filter; the latency target is set where P13's region move should take it, then tightened.

## D-028: Capacity by admission control, and no failure leaves a borrower in silence (2026-12-03)
Chose: calls in progress capped at bot processes x calls per process (CALLS_PER_BOT, default 20) through the dial worker's slots, with each bot process refusing calls past its cap; the embedding model loaded at process start; a dead-air watchdog on every call (10 s with no agent audio after the borrower stops: apology and SYSTEM_FAILURE, then hang up if that can't be heard); one LLM try with a holding line and one retry per call; end-of-call records spooled to disk when Postgres is down and replayed by the outbox worker.
Rejected: one big process for all calls (a Python process is capped near one core; past ~25-30 calls every call in it stalls at once); a fixed dial limit of 50 (twice what one process survives); handling each provider's errors separately (the failures that hurt are the silent ones: a dropped websocket raises nothing useful); stacked library retries (13 s of silence); failing the end-of-call write when Postgres is down (loses escalations and outcomes).
Why: LiveKit runs each agent job in its own process and stops workers taking jobs above a load threshold, with a prewarm step for models; outbound dialers pace to available capacity; voice platforms end calls on silence (Vapi's silenceTimeoutSeconds); store and forward is the standard answer to a database that is down for minutes.
Cost: more processes to run and route between; a borrower can wait up to ~13 s before the watchdog acts in the worst case; spooled records live on one machine's disk until replayed.
How we reduce the cost: capacity per core and provider limits measured on a server next (P13 deployment); the spool directory must be a persistent volume; the watchdog threshold matches SLO 2, so every firing is also counted against the error budget.

## D-029: Releases pinned as one ID, gated offline, shadowed, then canaried (2026-12-03)
Chose: a release ID over everything that shapes behaviour (prompt, tools, model snapshot, rules, corpus, memory fields, reply-check and audit prompts, code), recorded on every call; an acceptance rule in a file, checked by ops/gate.py against stable's eval; shadow replay of recorded borrower turns, judged against the same release's noise floor; a canary by case hash, compared on SLIs and audit findings, with a sample size worked out in advance; rollback by config, read per call.
Rejected: versioning the code alone (a prompt or model change alters behaviour with the same code); judging a candidate without a written rule (P10: both faster models looked close enough until checked against one); comparing shadow results against 100% agreement (the same release agrees with itself 83% of the time); a canary chosen per call (a borrower would meet two agents); a fixed canary duration (the calls needed depend on the failure rate being watched); rollback by redeploy.
Why: Google SRE's canarying practice (a slice of production, compared with the old release on the same days, rolled back on regression); Twitter's Diffy (real requests replayed to both versions, differences against the noise between two copies of the old one); progressive delivery tools (Argo Rollouts, Flagger) gate each step on metrics.
Cost: the scenario eval for every candidate (~$4-5); several days of canary before 100%; compliance regressions are too rare to see in canary rates, so they depend on the offline gates and the post-call audit.
How we reduce the cost: the gate reuses saved eval results; a single confirmed audit finding rolls back; the noise floor is measured once per stable release.
