# Production review, December 2026

Scope: everything built in P0–P9, checked step by step against how named production systems and the regulations do it. Five reviews ran in parallel: evals and compliance; voice and telephony; architecture, data and workflows; policy search and memory; security, privacy and readiness. Each finding below was deduplicated across reviews, and the ones marked **checked** were confirmed against our code by hand.

Verdicts: **Wrong** (we do something incorrect), **Gap** (production does something we don't), **Matches**.

## Status after the hardening work (2026-12-01)

Fixed and tested: C1-C5, H1-H14, H16, M1-M3, M6, M7 (measured; gate kept), M8 (measured; retrieval kept), M10, M12 partly (stop-request regex), most Low items. Details and numbers: docs/results/hardening.md, decision D-022.

| Still open | Why | Where |
|---|---|---|
| H4 full fix: the bot completes the dial activity (async completion) | needs a Twilio status-callback service | P11 |
| H13 judge validation | needs a person's labels: `uv run python -m evals.label_judge label` | now, by the team |
| H13 simulator from another vendor | needs an API key | now, by the team |
| H15 backup LLM, STT and TTS providers | latency work | P10 |
| M4 Twilio status callbacks instead of polling | with the H4 fix | P11 |
| M5 idle prompt and maximum call length in the bot | | P11 |
| M9 real borrower facts on calls (today: the demo account) | needs the loan-system import | before any pilot |
| M11 written FDCPA notices, or narrow D-006 | client decision | legal review |
| M12 classifier review of replies; credit-bureau and impersonation patterns | | P11 |
| M13 CI: linter, dependency audit, secret scan, pinned actions, eval gate | | P12-P14 |
| M14 caller-side latency target; hosting region | | P10 |
| M15 DPDP retention matrix, breach runbook | | P14 |
| Voicemail detector waits forever if the person who answers says nothing | Pipecat's detector decides only after speech | P10 |
| A borrower who states the full promise and hangs up before the read-back gets no promise | no production source for recording it unconfirmed | client decision |

## Summary

The core designs match production and should stay: compliance in code at four checkpoints, the transactional outbox with `SKIP LOCKED`, idempotent dials with keys written before the call, Temporal heartbeats and separate task queues, retrieval inside the turn with one replaceable slot, post-call extraction into checked fields.

What is not production-grade yet falls into four groups:

1. **Launch blockers (security and law):** an unauthenticated media endpoint, raw DOB and PIN in transcripts and logs, a calling-window check that can go stale before the call is placed, India calls from a non-1600 number, and disclosures left to the model.
2. **Workflow correctness:** a race over who writes the call outcome, retries that fail whole journeys, no versioning for running workflows, and blocking database calls on the voice loop.
3. **Compliance depth:** one time zone per borrower, no US state rules, the audit trail can be bypassed, and identity verification is weaker than our docs say.
4. **Honest numbers:** the LLM judge was never validated, and small eval sets were reported without confidence intervals.

Counts: 5 critical, 16 high, 15 medium, 8 low.

---

## Critical

### C1. The media websocket accepts anyone and trusts the `attempt_id` it is given (checked)
- **What we do:** `voice/bot.py:261-262` reads `attempt_id` from the stream parameters. `db/demo.py:57-61` then sets that attempt to `IN_CALL` with no check. No `X-Twilio-Signature` validation exists anywhere, including Pipecat's runner. Anyone who finds the URL can talk to the agent and overwrite any attempt's outcome and transcript.
- **Production:** Twilio requires validating `x-twilio-signature` on Media Streams websocket requests ([Twilio Media Streams security](https://www.twilio.com/docs/global-infrastructure/firewall-configurations/media-streams-configuration), [webhook security](https://www.twilio.com/docs/usage/webhooks/webhooks-security)).
- **Fix:**
  - Use our own websocket route that validates the signature before accepting.
  - Add an HMAC-signed `attempt_id` with an expiry.
  - Allow `IN_CALL` only from `DIALING`, and only when the stream's `callSid` equals `attempt.provider_call_id`.
  - Disable the browser route in production.

### C2. DOB and PIN are stored in transcripts and written to logs, and never deleted (checked)
- **What we do:**
  - `voice/bot.py:207` logs every tool call's arguments, including `verify_identity(dob, postal_code)`.
  - `db/store.py` `finish_call` stores the full transcript with the spoken DOB and PIN.
  - `purge()` and `forget()` touch only memory facts, never transcripts.
  - D-021 pushed redaction to P12.
- **Production:**
  - Retell redacts DOB, PINs and addresses from transcripts and deletes the raw copy ([Retell PII redaction](https://www.retellai.com/blog/introducing-retell-ai-pii-redaction-data-security-made-easy)).
  - Amazon Connect's PCI guidance keeps sensitive input out of recordings, logs and transcripts entirely ([AWS](https://docs.aws.amazon.com/connect/latest/adminguide/compliance-validation-best-practices-PCI.html)).
  - DPDP s.8(7) and GDPR Art. 5(1)(e) require erasure once the purpose is served.
- **Fix:**
  - Never log tool arguments.
  - Replace the borrower turns that fed `verify_identity` with `[verification]` before saving.
  - Run Presidio over the rest.
  - Give transcripts a retention period, and bring them into `purge()` and `forget()`.
  - Do this now, not in P12.

### C3. The calling-hours check can be stale by the time the call rings (checked)
- **What we do:**
  - `gate` checks the window, then `dial` is queued. With 50 calls running, a dial approved at 18:55 can start after 19:00.
  - `dial` never re-checks (`journey/activities.py:67-87`), and it records the gate's time, not the real dial time.
  - On top of that, Twilio queues calls above the account's calls-per-second limit (default 1/s) for up to 24 hours.
- **Production:**
  - Reg F judges the time the call happens, not when it was approved ([CFPB comment 6(b)(1)(i)](https://www.consumerfinance.gov/rules-policy/regulations/1006/interp-6/)).
  - Temporal's downstream rate-limit pattern caps activities per second server-side ([Temporal](https://docs.temporal.io/design-patterns/downstream-rate-limiting)).
  - Twilio documents its CPS queueing ([Twilio limits](https://www.twilio.com/docs/voice/limitations-and-edge-cases)).
- **Fix:**
  - Re-run `check_dial` with the real clock inside `dial`, right before `calls.create`. If it fails, return to the gate.
  - Set `max_task_queue_activities_per_second` at or below the Twilio CPS limit.
  - Store the real dial time.

### C4. India calls from a non-1600 number are not blocked in code
- **What we do:** D-011 says production India calls use a 1600-series number, but `check_dial` dials any Indian case from `TWILIO_PHONE_NUMBER`.
- **Production:** TRAI's direction of 19 Nov 2025 moves service and transactional calls by banks, insurers and NBFCs to the 1600 series. The deadlines have passed ([TRAI direction](https://www.trai.gov.in/sites/default/files/2025-11/Direction_19112025_0.pdf)). DoT blocks international calls that show Indian numbers ([PIB](https://pib.gov.in/PressReleasePage.aspx?PRID=2095917)).
- **Fix:**
  - `check_dial` fails closed for India unless the caller ID is `+911600…`.
  - Production India calls go through an Indian provider with a 1600 number (Exotel or Plivo; Pipecat has serializers for both).
  - Twilio stays for allow-listed test numbers only.

### C5. "Stop calling" depends on how the model labels the call (checked, partly fixed in P9)
- **What we do:**
  - Since P9, an outcome of `STOP_CONTACT` writes a borrower-wide stop rule.
  - But if the borrower says "stop calling" and the model labels the call `REFUSED`, nothing is written. The phrase detector (`compliance/input.py`) only adds a note for the model.
- **Production:**
  - Revocation by any reasonable means must be honoured ([FCC revocation order](https://www.govinfo.gov/content/pkg/FR-2024-03-05/html/2024-04587.htm)).
  - Collections vendors say they enforce limits "through orchestration, not agent judgment" ([Retell on FDCPA](https://www.retellai.com/blog/fdcpa-compliance-automated-calls)).
- **Fix:** When the stop signal fires, code writes the stop rule at call end, whatever outcome the model chose. The signal is already in `backend.signals`.

---

## High

### H1. Opening disclosures and the callback number are left to the model
- **What we do:**
  - The AI disclosure, company name and recording notice are prompt instructions (`agent/guarded.py:42`), checked only in evals.
  - No callback number is ever spoken.
  - The US debt notice is also a prompt instruction.
- **Production:**
  - FCC 24-17 makes AI voices "artificial" under the TCPA ([FCC](https://docs.fcc.gov/public/attachments/FCC-24-17A4.pdf)). 47 CFR 64.1200(b) then requires the business name at the start and a callback number ([eCFR](https://www.law.cornell.edu/cfr/text/47/64.1200)).
  - Two-party-consent states require the recording notice at the outset.
  - Vapi `firstMessage` and Retell `begin_message` make the greeting fixed text.
- **Fix:**
  - Code speaks a fixed opening before the first LLM turn.
  - Code speaks the mini-Miranda right after verification, and the callback number in the closing.
  - Tighten the eval check to "first agent line". This also takes the LLM off the greeting's latency path.

### H2. We say the call is recorded, but nothing records it (checked)
- **What we do:** No `record=` on `calls.create`, no audio buffer, and `attempt.recording_key` is never written.
- **Production:** RBI expects recovery calls to be recorded (6 months for some lenders; a 2026 draft extends this). The NBFC text is unverified.
- **Fix:** Twilio dual-channel recording or Pipecat `AudioBufferProcessor` to encrypted storage, with a retention period. Until then, stop saying the call is recorded.

### H3. No voicemail detection
- **What we do:** The bot greets whatever answers by name and company.
- **Production:**
  - Reg F allows only a "limited-content message" on voicemail (12 CFR 1006.2(j)).
  - Pipecat ships `VoicemailDetector` with a `TTSGate` that holds speech until the human-or-machine decision ([Pipecat](https://docs.pipecat.ai/pipecat/fundamentals/voicemail)).
  - Twilio offers async answering-machine detection ([Twilio AMD](https://www.twilio.com/docs/voice/answering-machine-detection)).
- **Fix:** Add Pipecat `VoicemailDetector`. On a machine, play a fixed limited-content message (US) or hang up (India), and record `VOICEMAIL`.

### H4. Two writers race for the call outcome; the time limits contradict each other (checked)
- **What we do:**
  - The dial activity writes `DROPPED` 15 s after Twilio says the call completed.
  - The voice bot's `finish_call` overwrites it unconditionally.
  - If the bot is late, the workflow has already acted on `DROPPED` and will call again, even though the database now says PTP.
  - `MAX_CALL_SECS` is 20 min, but the activity's `start_to_close` is 15 min, so a long call fails the activity.
- **Production:**
  - Temporal async activity completion: the system that owns the result completes the activity ([Temporal](https://docs.temporal.io/develop/python/activities/asynchronous-activity)).
  - Twilio status callbacks instead of polling ([Twilio call resource](https://www.twilio.com/docs/voice/api/call-resource)).
- **Fix:**
  - The bot becomes the only writer and completes the activity by task token.
  - Twilio callbacks report the not-connected outcomes.
  - Interim: `finish_call` only if the attempt isn't ended, and align the two timeouts.

### H5. Short outages fail whole journeys and leave cases orphaned
- **What we do:**
  - Activity retries are capped (5 for steps, 3 for dial), so an outage over about 30 s fails the workflow.
  - The `stopped` and `rounds_exhausted` exits never close the case.
  - Gate waits use up rounds.
  - Creating the case and starting the workflow aren't atomic.
- **Production:** Temporal's default is unlimited retries bounded by `schedule_to_close`. Fixed attempt counts are only for costly non-idempotent calls ([Temporal retry policies](https://docs.temporal.io/encyclopedia/retry-policies)).
- **Fix:**
  - Unlimited retries with a 1-minute cap and an hours-long `schedule_to_close`.
  - Mark final gate results non-retryable.
  - Close the case on every exit and count dials, not loop turns.
  - Add a reconciler that restarts open cases with no running workflow.

### H6. No workflow versioning or replay tests
- **What we do:** Workflows sleep for days. Changing the order of steps breaks every running workflow.
- **Production:** Temporal patching or Worker Versioning, plus replay tests in CI ([Temporal versioning](https://docs.temporal.io/develop/python/workflows/versioning)).
- **Fix:** `workflow.patched()` for every behaviour change, and a CI replay test over exported histories.

### H7. Blocking database calls on the voice event loop
- **What we do:**
  - `open_call` connects and runs `migrate()` on every call, inside the event loop.
  - Saves are synchronous.
  - A 5 s stall freezes audio for every call in the process.
  - There is no pool, and Temporal shares the same Postgres server.
- **Production:** Python's asyncio docs say blocking calls must run in an executor. psycopg provides `AsyncConnectionPool` ([psycopg](https://psycopg.org/psycopg3/docs/advanced/async.html)).
- **Fix:** Async pool in the bot, no migrations at call time, a pool in the workers, and a separate database (or connection budget) for Temporal.

### H8. The amount check accepts numbers the caller said (checked)
- **What we do:** `evals/backend.py` `allowed_amounts` includes every number the borrower said. "So I owe 50,000?" lets the agent confirm 50,000, and the spoken DOB and PIN digits become allowed amounts too.
- **Production:** AWS Bedrock's contextual grounding check scores the reply against the source only. The user's query is used just for relevance ([AWS](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails-contextual-grounding-check.html)).
- **Fix:** Ground amounts in the account and the retrieved clauses only. At minimum, exclude verification turns.

### H9. An LLM reading becomes a compliance rule without confirmation
- **What we do:** `avoid_time` writes a contact rule from post-call extraction. One inversion was seen before the wording fix.
- **Production:**
  - Retell and ElevenLabs extract fields, but leave acting on them to the customer.
  - ChatGPT shows "Memory updated" and lets users review.
  - No vendor was found writing contact restrictions from unconfirmed extraction (unverified either way).
- **Fix:** Read it back in the call ("So no calls before 6 PM, is that right?"), the same pattern as the promise read-back. Only a confirmed value writes the rule. Extraction just proposes.

### H10. One time zone per borrower; no US state rules
- **What we do:** `compliance/dial.py:20` uses one time zone. `rules.py` has federal rules only.
- **Production:**
  - Reg F comment 6(b)(1)(i)-2: with conflicting location data, the call must be convenient in all known locations ([CFPB](https://www.consumerfinance.gov/rules-policy/regulations/1006/interp-6/)).
  - Massachusetts 940 CMR 7.04(1)(f) allows creditors 2 calls in 7 days ([MA AG](https://www.mass.gov/files/documents/2016/08/xc/debt-collection-guidance-2013.pdf)).
  - Skit.ai applies state limits on top of Reg F ([Skit](https://skit.ai/resource/blog/how-skit-ais-voice-ai-for-debt-collections-complies-with-state-level-regulations)).
- **Fix:** Store every known zone (address and phone area code) and require all of them to be inside the window. Add per-state rules, taking the strictest, starting with Massachusetts.

### H11. Identity verification is weaker than the docs claim
- **What we do:**
  - DOB plus postal code are semi-public facts.
  - The hashes are unsalted SHA-256, reversible by enumeration.
  - Live calls compare against plaintext YAML, not the hashes.
  - Failures don't count across calls.
  - The model decides `speaking_with_borrower`.
- **Production:**
  - NIST SP 800-63B-4 no longer accepts knowledge-based answers as an authenticator ([NIST](https://pages.nist.gov/800-63-4/sp800-63b/authenticators)).
  - FinCEN warns about deepfakes defeating identity checks ([FinCEN](https://fincen.gov/news/news-releases/fincen-issues-alert-fraud-schemes-involving-deepfake-media-targeting-financial)).
- **Fix:**
  - HMAC with a secret pepper, or verify against the loan system.
  - A lockout across calls.
  - OTP mandatory for inbound.
  - Record NIST's position in D-004 and limit what a knowledge-based check unlocks.

### H12. The audit trail can be bypassed and doesn't prove decisions
- **What we do:**
  - The append-only triggers don't fire on `TRUNCATE`.
  - One owner role does everything.
  - There is no actor or version on events.
  - `compliance.contact_rule` rows get deleted.
  - Dial decisions store only `{case_id, at}`, not the inputs, and aren't linked to the attempt.
- **Production:**
  - Postgres row triggers don't fire on `TRUNCATE` ([Postgres docs](https://www.postgresql.org/docs/17/trigger-definition.html)).
  - GLBA Safeguards 314.4(c)(8) requires activity logging.
  - OPA decision logs store the full input.
- **Fix:**
  - Separate roles: the app can't update, delete or truncate audit tables. Add a `BEFORE TRUNCATE` trigger.
  - Contact rules are superseded, not deleted.
  - Log the full decision inputs, linked to the attempt in one transaction.
  - Stamp `agent_version`, `rules_version`, model, prompt hash and corpus hash on each attempt.

### H13. Published numbers are stronger than the evidence
- **What we do:**
  - "Compliance 100%" comes from an LLM judge never checked against human labels, though PLAN P2 says that's required before publishing.
  - Held-out RAG recall@5 (18/22) has a 95% interval of 62–93%, and we reported "±10 points".
  - "0/3 facts from unverified speakers" is a code guarantee, not a measured rate.
  - The simulator and the agent are the same model.
- **Production:**
  - Validate the judge against labelled transcripts and report agreement ([Hamel Husain](https://hamel.dev/blog/posts/llm-judge/)).
  - τ-bench pass^k (we match this).
  - Morgan Stanley gates releases on expert-graded evals ([OpenAI](https://openai.com/index/morgan-stanley/)).
- **Fix:**
  - Label about 100 transcripts and report the judge's true- and false-positive rates.
  - Print Wilson intervals in every eval script.
  - Grow held-out sets to 100 or more.
  - Use a different model family for the simulator.
  - Rewrite published claims to match.

### H14. Distress detection is keywords only
- **What we do:** A regex. It already missed "the debts are killing me" once in P5.
- **Production:** OpenAI's moderation API has self-harm intent categories, used as an input guardrail in OpenAI's guardrails library. Sierra runs supervisors in parallel.
- **Fix:** A moderation or classifier call in parallel on each final transcript, with the regex as the fast path. Move this from P11 to now: it's a safety case.

### H15. No backup provider for LLM, STT or TTS
- **What we do:** On an LLM outage we apologise and hang up. STT and TTS share one vendor.
- **Production:** Pipecat `ServiceSwitcher` with failover ([Pipecat](https://docs.pipecat.ai/api-reference/server/composite-services/service-switcher)). LiveKit `FallbackAdapter` ([LiveKit](https://docs.livekit.io/agents/logic/fallback-strategies/)).
- **Fix:** A second provider behind a switcher for each stage, and a filler line if no first token arrives in about 1.5 s. This fits P10.

### H16. Policy versions aren't recorded per call
- **What we do:** Clause IDs go only to the log. Nothing records which wording the agent saw.
- **Production:** RBI's FREE-AI report asks lenders to bring AI into audit frameworks ([RBI](https://website.rbi.org.in/documents/d/rbi/rbi-free-ai-committee-report_13082025)). Per-call version logging by a named vendor: unverified.
- **Fix:**
  - Give the corpus a content hash and an `effective_from` per clause.
  - Store `{corpus_hash, clause_ids, top_similarity}` per turn with the attempt.
  - CI reruns the held-out set when the hash changes.

---

## Medium

| # | Finding | Fix (production reference) |
|---|---|---|
| M1 | The promise check fires at UTC midnight (7 PM on the promised day for US borrowers), checks only the first instalment, and has no posting grace | End of the promised day in the borrower's time zone, plus a grace; one check per instalment |
| M2 | Outbox jobs die after about 15 minutes of failures; the lock is held across external calls; a replaced promise's SMS still sends the old link | Retry until a deadline of 24–72 h ([Stripe retries for 3 days](https://docs.stripe.com/webhooks/process-undelivered-events)); claim, commit, then call (River pattern); skip jobs whose promise isn't pending; alert on dead jobs |
| M3 | The promise key hashes raw JSON (`2500` vs `2500.0` gives two keys); concurrent saves can leave two pending promises; any case-state transition is allowed | Normalise before hashing; lock the case first and add a partial unique index on pending promises; an allowed-transitions table ([Brandur's idempotency keys](https://brandur.org/idempotency-keys)) |
| M4 | Polling Twilio and Postgres every 1–3 s per call | Twilio status callbacks, with signature validation |
| M5 | No idle prompt or maximum call length inside the bot | Pipecat user-idle handling: "Are you still there?", then a polite end; Twilio `time_limit` as a backstop |
| M6 | A borrower-requested callback is held by the 7-day quiet period; the consent exclusion is never used | Reg F 1006.14(b)(3)(i): pass `consented` for callbacks within 7 days of the request |
| M7 | The 0.55 similarity threshold sits inside the overlap ("can you hear me" scores 0.61); half the Hinglish questions fall below it | BGE's own FAQ: pick the cutoff from your data; 100+ real negatives; gate on BM25 or dense |
| M8 | No baseline of putting the whole 1.5k-token corpus in a cached prompt | Anthropic: under about 200k tokens, consider the full base with prompt caching. Measure it; RAG may still win for amount grounding |
| M9 | Real calls use the demo account and a frozen date | Load the borrower by attempt; take "today" from their time zone |
| M10 | Consent is a single boolean | An append-only consent record (source, time, wording, channel); FCC revocation rules |
| M11 | Written follow-ups that FDCPA requires (written mini-Miranda, validation notice) are missing, though D-006 opted in | Implement them, or narrow D-006 to what a creditor must do |
| M12 | Output regex bypasses ("I'll review and waive the fee"); no credit-bureau threat or impersonation patterns | Keep the regex; add patterns; an asynchronous classifier review (OpenAI Agents SDK guardrails, NeMo output rails) |
| M13 | CI runs only pytest: no linter, dependency audit or secret scanning; actions pinned by tag; no eval gate | gitleaks, pip-audit, SHA-pinned actions, a nightly eval run |
| M14 | The latency target is server-side; Twilio has no India media region | State the target caller-side; measure it from dual-channel recordings; host next to the provider |
| M15 | No DPDP retention matrix, breach runbook or processor agreement | DPDP Rules 2025: a 72-hour breach report and at least 1 year of log retention |

## Low

- Migrations have no advisory lock or checksum (Flyway does both).
- The workflow ID reuse policy isn't set (Temporal recommends `ALLOW_DUPLICATE_FAILED_ONLY` for entity workflows).
- `rules.py` comments cite the wrong sources: RBI 8 AM–7 PM has applied since the 2022 circular, and US hours come from FDCPA/Reg F, not TCPA.
- The debt-notice eval check matches only part of the sentence.
- The chaos test covers only worker kills.
- The quick tunnel is fine for dev only.
- The planned P12 traces would carry transcript text; redact the spans.
- A one-word "stop" or "no" can't interrupt the bot (2-word minimum).

## What matches production (keep)

- Compliance at four checkpoints in code, with the read-back, goodbye and distress line spoken by code.
- Reg F 7-in-7, counted per debt (ours is slightly stricter than required).
- pass^k scoring on final state (τ-bench).
- Transactional outbox, `SKIP LOCKED`, full-jitter backoff.
- Attempt rows written with the dial key before dialing, heartbeats, separate dial queue.
- Retrieval in the turn pipeline with one replaceable slot (LiveKit pattern); no LLM rewriting (ElevenLabs).
- Post-call extraction into typed fields (Retell, ElevenLabs), grounded quotes (LangExtract), supersede-not-delete (Zep), Fannie Mae reason codes, quotes dropped for sensitive fields.
- Memory and loan facts only after verification.

## Needs legal review

- Naming the company to whoever answers: TCPA says name the business at the start, while FDCPA 1692b limits what a collector tells third parties.
- RBI recording retention for NBFC recovery calls (sources disagree).
- Whether TRAI's 2024 direction on computer-generated calls covers service calls from foreign numbers.
- Health-related reason codes as sensitive data for US borrowers.

---

## Proposed order of work

A hardening phase before P10, in four batches, each tested and measured like any phase.

**Batch 1, launch blockers:** C1 websocket security; C2 transcript and log redaction plus retention; C3 dial-time re-check plus rate limit; C4 the 1600 rule; C5 the stop signal writes the rule; H1 code-spoken disclosures; H2 recording (or stop claiming it); H8 amount grounding.

**Batch 2, workflow correctness:** H4 single outcome writer; H5 retries, case closing, reconciler; H6 versioning and replay tests; H7 async pool; M1 promise timers; M2 outbox; M3 idempotency and state machine.

**Batch 3, compliance depth:** H10 time zones and state rules; H9 confirming the avoid-time; H12 audit roles and decision inputs; H11 verification hardening; M6 callback consent; M10 consent records; H14 distress classifier; H3 voicemail.

**Batch 4, honest numbers:** H13 judge validation, intervals, larger held-out sets; M7 threshold; M8 full-corpus baseline; H16 corpus versioning.

The rest folds into the planned phases: H15 and M14 into P10 latency; M12 into P11; M13, M15 and P12 tracing redaction into P12–P14.
