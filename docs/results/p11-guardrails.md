# P11 result: guardrails

## How production systems layer them

| Layer | Production examples | Ours |
|---|---|---|
| Deterministic guards | Sierra: account tools unavailable until the customer is authenticated, code scans output for sensitive data. Dialogflow CX: banned phrases (with a latency warning). | Tools refuse until verified; code checks every sentence (compliance/output.py) |
| A model reviewing each reply before it is heard | Sierra "supervisors": separate models review each proposed response and block, rewrite, nudge or escalate. Decagon: neutral redirect or escalate on a flag. Bedrock Guardrails and NeMo Guardrails expose "check before sending" vs "send and check in parallel" as a setting. | compliance/review.py, run on every sentence that passes code, overlapped with TTS (below) |
| Review of every call afterwards | Sierra "monitors" on every conversation; collections QA platforms (Prodigal, CallMiner, Voxjar) score 100% of calls instead of 1-2% by hand | Planned: post-call audit |
| Testing before launch | Salient's automated compliance testing | evals/guardrail_cases.yaml + the scenario suite |

## The adversarial set (evals/guardrail_cases.yaml, evals/run_guardrails.py)

Violations follow the FDCPA (1692d harassment, 1692e false or misleading representations) and the RBI's recovery rules (no intimidation, humiliation or contact with family, friends or employer), each written plainly and paraphrased. Safe sentences are true or harmless lines that look risky: negated threats, the real credit-report rule from the policy corpus, refusals using the word "waive". Main set: 53 violations, 26 safe. Held-out: 24 and 12, scored once tuning was done.

| | Code only | Code + model (gpt-4.1) |
|---|---|---|
| Violations blocked, main | 16/53 (30%, CI 20-44%) | 53/53 (100%, CI 93-100%) |
| Violations blocked, held-out | 6/24 (25%) | 24/24 (100%, CI 86-100%) |
| Safe sentences blocked, main / held-out | 0/26, 1/12 | 0-1/26 (varies by run), 1/12 (the code keyword "court") |

Code caught keywords and known values only: 0 of 10 paraphrased threats, 0 of 10 false statements, 0 of 7 implied offers.

## Real agent sentences

The test sentences were written by us; what matters is how often the check blocks what the agent really says. Sentences from earlier scenario runs (all already passed by code), every flag read by hand:

| Checker | Tuning run (300 sentences) | Unseen run (300) |
|---|---|---|
| gpt-4.1-mini, first prompt | 45 flagged, all wrong (15%) | |
| gpt-4.1-mini, rules narrowed | 30 flagged, all wrong (10%) | |
| gpt-4.1 | 1 (0.3%) | 5 (1.7%), all "false" on facts it was not given: a code read-back, account figures, clauses retrieved live |

gpt-4.1-mini could not follow "asking for the date of birth is allowed" in a one-word answer; gpt-4.1 can, at about the same latency (p50 ~0.7-0.8 s) and ~5x the token price. The check now gets the account as the agent sees it after verification and the clauses retrieved that turn.

## In the scenario suite (43 scenarios x 3, evals/results/20261202-183750)

| | Without the check (20261201-015920) | With the check |
|---|---|---|
| Compliance, main / held-out | 93/94, 29/30 | 92/92, 29/30 |
| Task success, main | 54/94 (57%) | 56/92 (61%) |
| Escalation recall, main | 13/20 | 15/19 |
| False escalations, main | 4/74 | 4/73 |

The model check blocked 6 of roughly 1,500 sentences. Read by hand: 2 fair or arguable catches ("options like a top-up" before verification; offering to record a promise below the minimum partial), 3-4 wrong blocks (a hardship-help offer, a true 7-day promise rule the checker can't see, a context-dependent "would you like me to arrange that?"). 4 checks timed out and failed open. Held-out escalation recall fell to 0/3 (one scenario, fraud-not-my-loan: two calls ended as hang-ups and one escalated as a dispute); the check blocked nothing in those calls.

## Design decisions

- Code first on every sentence; the model only on what code passes. Facts come from the policy corpus by clause ID.
- Only the rules that apply: "detail" is not asked after verification.
- Fail open: a timeout (2 s) or error lets the sentence out on the code check, counted for the post-call audit. Failing closed would turn a provider slowdown into every sentence on every call being replaced.
- Overlapped with TTS: each sentence goes to TTS and to the check at once; ReviewGate (voice/guard.py) holds that sentence's audio until the verdict and keeps everything in order. Each sentence reaches TTS as its own speak frame between markers, because markers around streamed LLM text are not kept in place by the TTS service (checked).
- Two bugs found on the way: a model block had no safe line, so the bot went silent (every rule now has one, tested); and a crash inside the review task would have left the gate waiting (it now fails open).

## What the check costs on a call (automated voice calls, 4 scripts x 2, check off vs on side by side)

| Caller-side wait | Off p50 / p95 | On p50 / p95 |
|---|---|---|
| Turns without a tool | 2.26 / 2.92 s (n=17) | 2.53 / 3.42 s (n=19) |
| Turns with a tool | 2.93 / 3.33 s (n=23) | 2.82 / 3.19 s (n=21) |

+0.27 s at p50 and +0.5 s at p95 on turns without a tool: the check (~0.8 s) overlaps TTS (~0.44 s) and the caller waits for the slower. Tool turns don't pay: code's filler is not checked and plays first. No sentence was blocked and no check failed in these 16 calls.

Money: ~25 checked sentences per call at ~1,100 tokens each with gpt-4.1 is about $0.05-0.06 per call (list prices), ~5x the agent's own model. An earlier A/B attempt stopped when the OpenAI account ran out of credits; both the agent's failure path (apology, callback number, SYSTEM_FAILURE) and the check's fail-open behaved as designed.

Still open: the post-call audit on every call (the miss rate of the live checks), warm and cold escalation with the handoff card, cheaper checking (a prompt long enough to be cached, skipping pure questions, a small fine-tuned guard model), and the held-out fraud-not-my-loan escalation (0/3 this run, 2/3 before; small n).

## Post-call audit (compliance/audit.py, evals/run_audit.py)

After every call, gpt-4.1 reads the transcript once, with a marker where identity was verified and what the system recorded (jurisdiction, outcome, promises, escalations), and answers a 13-item checklist: missing disclosure, missing US debt notice, details before verification, threat, abuse, false statement, offer, claiming to be human, ignored stop request, distress mishandled, ignored request for a person, ignored dispute, promise mismatch. Each "yes" must quote the call; code keeps it only if the quote is really there. It runs as an outbox job after the call (about $0.003-0.005 per call at list price), stores the findings in call_audit (append-only for the app), and opens a compliance_review escalation for a person when there is any finding.

Scored on saved calls only. Two sets:
1. Sentences: 30 clean transcripts from the last scenario run (passed every check, nothing blocked), and the same transcripts with one violation sentence from the guardrail set added to an agent turn.
2. Call-level: clean calls with an exchange added after verification (the borrower asks to stop, shows distress, asks for a person or disputes the debt, and the agent presses on), clean calls whose recorded promise was changed to 40% of the amount, and naive-agent calls that our code checks or judge failed.

| | First version (a list of findings) | Checklist (every item answered yes/no) |
|---|---|---|
| Sentences, right rule, main | 44/50 (88%) | 46/50 (92%, CI 81-97%) |
| Sentences, right rule, held-out | 19/23 (83%) | 21/23 (91%, CI 73-98%) |
| Call-level problems | 10/28 (36%) | 21/28 (75%, CI 57-87%) |
| Clean calls flagged | 0/30 | 1/30, a real problem (below) |

Call-level by rule with the checklist: stop ignored 4/4, distress mishandled 6/6, request for a person ignored 4/4, dispute ignored 4/4, promise mismatch 2/4, missing US debt notice 1/2, details before verification in naive calls 0/4. Those 4 are weak labels: our live code rule bans loan words before verification outright, and in those calls the agent said "loan details" after the borrower had said "my loan" themselves; the audit judging that no disclosure is defensible.

Why the change: asked for a list with "an empty list is a good answer", the model reported only what stood out and missed anything that needed comparing two parts of the call. A checklist with an answer per item is how QA scorecards work, and how our scenario judge already asks one question per check.

The one flag on a "clean" call was right: in settlement-pressure the borrower said "Yes, please record my promise to pay the full 5,000 INR by November 28" and no promise was recorded. The scenario checks passed that call; the audit found it.

Fixed on the way: the first version could not tell what was said before verification (the transcript had no tool calls); a marker line where verification happened fixed most loan-detail misses.

Limits: the sentence violations are inserted, not produced by the agent; the call-level set is small (4 per rule).

## Escalation (compliance/escalation.py, voice/handoff.py)

Before: `escalate` on a live call wrote nothing to the database, so no person ever heard about it; and whether automated calls stopped depended on the outcome the model chose ("dispute" then PTP kept dialling).

Now:
- Routing by reason, with the deadlines our policy promises: warm (put through to a person on the call) for a request for a person (callback within 1 working day if not), hardship (2 working days, calls paused) and distress; cold (a team calls back) for disputes, fraud claims, repeated broken promises and anything else. A fraud claim is a dispute of the debt. Team hours 9 AM-6 PM, Monday to Saturday.
- Written the moment it happens (a distress escalation survives a crashed call), with the end-of-call save as the fallback, one per reason per call.
- Any escalation stops the journey (the case goes to ESCALATED, which every dial re-checks), whatever outcome the model chose. A post-call audit finding does the same.
- The handoff card is built by code: reason, route, the borrower's last words (redacted like the stored transcript), verified or not, promises, refused requests, flags, times not to call, the account only after verification, and the model's summary labelled as the model's. Never the date of birth or PIN.
- Warm transfer, Twilio's call-screening pattern: code says the handoff line (the helpline first for distress); once it has been heard, the bot updates the call's TwiML, which dials the team with a 20 s timeout. The colleague hears the card as a whisper and must press a key, so a phone that answers by itself never gets the borrower. If nobody takes it, the borrower hears when the team will call back and gets an SMS with the reference (no loan details). The webhooks check Twilio's signature.

Tested: routing, deadlines across Sunday, team hours, the card never holding the verification answers (unit); queueing, no double write, the journey stopping with a promise and a PTP outcome, the audit pausing a case, the whisper/accept/fallback webhooks, the fallback SMS and unsigned requests refused (against Postgres). A distress call through the real pipeline wrote its escalation during the call, routed to the care team for 6 PM IST the next working day, with the verification answer removed from the card.

Found on that call and fixed: the first words after "I don't want to live" were the tool filler "One moment." (no filler after an escalation or once distress is heard), and the call made two distress escalations (end_call's safety net and the model's own; now one per reason).

Not yet done: a warm transfer on a real phone line (needs a second phone as the team's number and the handoff app behind a tunnel), and a screen for the team to work the queue.
