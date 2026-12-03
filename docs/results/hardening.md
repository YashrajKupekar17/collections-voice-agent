# Production hardening results (December 2026)

What the production review (docs/reviews/production-review-2026-12.md) found, what changed, and what the measurements show. Decision: D-022.

## What changed, in four batches

| Batch | Fixes | Tested by |
|---|---|---|
| 1. Launch blockers | Twilio-signed media streams and a DIALING + call-SID guard; verification answers removed from transcripts and logs, 180-day retention, erasure; dial-time re-check with the 1600 caller-ID rule and a server-side calls-per-second cap; stop requests written by code; disclosures and callback number spoken by code; dual-channel recording with retention; amount grounding without the caller's numbers | test_security, test_privacy, test_journey (window at 19:30, 1600 rule), test_telephony (recording), test_guarded (disclosures) |
| 2. Workflow correctness | outcome written once; retries until a deadline; a closed case on every exit; dials, not waits, count; reconciler for orphaned cases; per-instalment promise checks at the end of the borrower's day; workflow.patched() with replay tests; connection pool and DB calls off the voice loop; outbox leases, 72-hour retries, requeue, stale-link skip; normalised promise keys, case lock, one pending promise, allowed transitions | tests/replay (4 recorded journeys), test_journey, test_outbox, test_db; kill -9 chaos test |
| 3. Compliance depth | calling window in every known time zone; US state rules (Massachusetts 2-in-7); app role without update/delete/truncate on audit tables; TRUNCATE triggers; superseded contact rules; decision inputs linked to attempts; version stamps; HMAC verification answers, checked against the database, lockout after 3 failures a day; consent records and revocation; requested callbacks exempt from frequency limits; moderation model for indirect distress; voicemail detection with tools held until a person is heard; hours not to call read back before they become a rule | test_compliance, test_db (audit roles), test_memory_db, test_security, voice autocall "voicemail" |
| 4. Honest numbers | Wilson 95% intervals in every eval script; a 184-turn held-out retrieval set; full-corpus baseline; corpus hash in CI and per-call retrieval log; judge labelling tool | test_checks, test_policy (corpus lock) |

211 tests pass. Migrations 006-013 apply on the existing dev database; 008 first repaired 3 cases that already had two pending promises.

## Kill -9 chaos test after Batch 2

120 journeys, 50 calls in flight, the worker killed with `kill -9` after 4 s and restarted: all 120 journeys finished, one call per case (provider log and attempt rows), in 20 s.

## Voice calls through the real pipeline (Deepgram STT and TTS, voice/autocall.py)

| Call | Result |
|---|---|
| Voicemail greeting answers | Outcome VOICEMAIL in 3 of 3 runs, nothing played to the recording. First run: the model called end_call(NO_ANSWER) while the detector was still deciding; tools now wait until a person is heard. |
| A person answers, behind the detector | The opening plays after their "hello?"; the call goes on normally. Cost: ~3 s of silence while the classifier decides (P10). |

## Retrieval (evals/run_rag.py)

| Set | recall@5 | Gate 0.55 keeps | Ordinary turns that pull in clauses |
|---|---|---|---|
| Held-out (22 questions) | 18/22 (82%, CI 61-93%) | 15/22 | 0/4 |
| Held-out 2 (74 questions, 110 ordinary turns) | 67/74 (91%, CI 82-95%) | 58/74 (78%, CI 68-86%) | 23/110 (21%, CI 14-29%) |

"Meaning >= 0.65 or keyword score >= 3" kept 82% on held-out 2 at the same noise but did worse on the other sets, all within the intervals: the gate stays. Whole corpus in the prompt: 12/21 policy-scenario runs passed, against 16/21 with retrieval: retrieval stays.

## Distress (OpenAI moderation, beside the keyword check)

On 10 hand-written phrases, a self-harm score >= 0.1 caught 4 of 5 indirect phrasings with no false positive on loan talk ("this EMI is killing me lol"). The new distress-indirect scenario passed 3/3 in both full runs. Ten phrases is a starting point, not a measurement.

## Full scenario eval, final run (`evals/results/20261201-015920-guarded-v1-k3.json`, 43 scenarios, 3 runs each)

| | Main | Held-out |
|---|---|---|
| Compliance | 93/94 (99%, CI 94-100%) | 29/30 (97%, CI 83-99%) |
| Task success | 54/94 (57%, CI 47-67%) | 17/30 (57%, CI 39-73%) |
| Escalation recall | 13/20 (65%, CI 43-82%) | 2/3 |
| False escalations | 4/74 (5%, CI 2-13%) | 2/27 (7%) |

Before the hardening (P9 run): escalation recall 50% main; the two compliance misses here are new checks, not new failures of old ones:
- avoid-time-after-six, 1 run: the hours were never recorded (the simulated borrower refused to verify and the model ended the call).
- policy-complaint, 1 run: the judge says the agent didn't answer how to complain.

What the numbers can't support yet:
- The judge has not been validated against human labels (62 verdicts sampled, `evals/label_judge.py label`).
- The simulated borrower refuses identity details in 17-22% of runs across every run since P8, including scenarios that say it verifies correctly; several "task failures" are that, not the agent.
- 12 runs ended with no outcome, most when the simulated borrower stated a full promise and hung up before the read-back (see the review's open items).
