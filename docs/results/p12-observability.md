# P12 result: observability

## What is recorded where

| What | Where | Content? |
|---|---|---|
| Trace: one per call, spans per turn and per service (STT, LLM, TTS) with timings, models, token counts, versions, the attempt ID | Jaeger locally (docker compose); any OpenTelemetry backend in production | No: an allow-list of attribute keys |
| What was said | attempt.transcript in Postgres: redacted, 180-day retention, erasable | Yes, under those controls |
| Audio | Twilio, two channels, 180-day retention | Yes |
| What the borrower waited per turn | attempt.turn_waits | Numbers only |
| Outcomes, audit findings, escalations and deadlines | attempt, call_audit, escalation | Already there |

A complaint ("the bot went silent and hung up") is traced from the phone number to the attempt in Postgres, from attempt.id to the trace (which turn, which service, how long, which error), and to the transcript only if needed. The phone number is never in the trace.

## Spans carry content unless filtered

Pipecat's spans record the STT transcript (before verification, the borrower reading out their date of birth and PIN), the full LLM prompt and reply, the system prompt with the borrower's name, and the TTS text; there is no switch to turn it off. voice/tracing.py wraps the exporter with an allow-list of attribute keys (the OpenTelemetry Collector's redaction processor with allowed_keys, done in-process); exception events keep only their type, error statuses lose their message. An allow-list, so an attribute Pipecat adds in an upgrade is dropped by default.

tests/test_tracing.py builds spans with Pipecat's own attribute functions: without the filter all six planted values (DOB, PIN, name, phone, amount, the borrower's words) reach the exporter; with it, none do, and timings, models and the attempt ID still do.

On a real call (voice/autocall.py read-dob with TRACING=on): 38 spans reached Jaeger (1 conversation, 6 turns, 8 STT, 7 LLM, 16 TTS), all found by attempt.id; none of "1992", "411014", "Rahul", "fifth of May", "5000", "5,000", "twenty seventh", "payment link" appeared anywhere in the exported trace; only allow-listed keys were present. The turn waits stored for that call (4.06, 3.08, 3.18, 2.23, 2.59 s) were within ~0.1 s of the harness's own caller-side measurement.

## SLOs (ops/slo.py)

| SLO | SLI | Target |
|---|---|---|
| How it feels | Turns where the borrower waited at most 3.0 s for the first audio | 95% over 28 days |
| Whether it works | Answered calls that ended with a real outcome: not SYSTEM_FAILURE or DROPPED, none missing, no wait over 10 s | 99% |
| Whether it is lawful | (a) Confirmed high-severity audit findings; (b) escalations handled by their deadline | (a) at most 1 per 1,000 audited calls; (b) 99% |

The report prints each SLI, its target and the error budget left. On the dev database it reads 62.6% of answered calls working over the last 2 days: 32 calls the test harness ended as DROPPED when its script ran out, and 20 SYSTEM_FAILUREs, most from the OpenAI credit outage on 2 December. The report reads the data right; the dev database is test traffic.

Measured wait per turn comes from our own observer (VAD stop minus its silence window, to the first BotStartedSpeaking), not Pipecat's latency observer, which emitted no record for a third of turns in P10.

Not yet: dashboards and alerts on the SLIs (P13, with load), a screen for the team to resolve escalations (the resolution column is set by hand for now), caller-side latency on real phone calls (the phone network both ways).
