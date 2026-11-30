# P7 result: one durable workflow per case

Date: 2026-11-30. Design: D-019. Temporal 1.25 in Docker Compose, on our Postgres.

## The journey

```
gate (compliance check 1) ── blocked ──> wait until it can pass (8 AM tomorrow, ...) or stop (stop-contact)
  │ allowed
dial (at most N at once) ──> outcome
  ├─ PTP ──────────> wait until the day after the promised date ──> kept: case CURED, closed
  │                                                                   broken: call again
  ├─ STOP_CONTACT, DISPUTE, DISTRESS, ... ──> case DO_NOT_CONTACT / ESCALATED, closed
  ├─ CALLBACK_REQUESTED ──> wait until the requested time
  └─ no answer, busy, ... ──> wait 3 hours, call again
A payment signal ends any wait: case CURED.
```

## Tests (Temporal's time-skipping server, real Postgres)

| Test | Result |
|---|---|
| Kept promise | 1 call, promise kept, case CURED and closed |
| Broken promise, then kept | 2 calls, promises "broken" then "kept" |
| No answer, then stop-contact | 3 calls, case DO_NOT_CONTACT |
| Daily limit | Calls at 10:25, 13:25, 16:25; the gate blocked 19:25 (window and 3-a-day limit); next call 08:00 the next day |
| Dial retried after the result was lost | 1 call; the retry looked the call up |
| Dial limit 2, six cases | never more than 2 calls at once |
| Payment signal during a wait | journey ends CURED after 1 call |
| Stop-contact flag | 0 calls |

## Kill test (real Temporal server)

`journey/chaos.py`: start N journeys, `kill -9` the worker 4 s in, while calls are in progress, then start a new worker. Every call lasts 3 s and ends STOP_CONTACT.

| Run | Journeys | Dial limit | In progress at the kill | Finished after restart | Calls per case |
|---|---|---|---|---|---|
| 1 | 20 | 5 | 5 | 20 / 20 in 16.7 s | 1 |
| 2 | 50 | 10 | 10 | 50 / 50 in 20.0 s | 1 |
| 3 | 50 | 10 | 10 | 50 / 50 in 19.8 s | 1 |

0 double calls, 0 lost journeys. Calls in progress at the kill always equalled the dial limit.

## Found while building

- **A dead worker would have held calls for 15 minutes.** Temporal notices a lost activity only when its timeout expires, and a dial's timeout must cover a long call. The dial now heartbeats every 0.5 s during a call; when heartbeats stop for 10 s, Temporal retries it on another worker. Most of the ~17-20 s recovery is that 10 s.
- **Two clocks.** Attempt rows took Postgres's clock while the gate counted with the workflow's clock, so in tests (where workflow time jumps ahead) the daily count was wrong. Attempts now record the workflow's time. In production both clocks agree; the fix makes it explicit.

## Limits and open items

- Calls are a stand-in (`journey/phone.py`). The real dial activity places the call through telephony with the attempt ID, then waits, heartbeating, until the voice bot writes the attempt's outcome. The P7 milestone (a real phone call ending in a promise and a scheduled follow-up) needs that wiring.
- The kill test kills the worker, not Temporal or Postgres. Those are P13 chaos tests.
- One case per workflow with up to 12 rounds; the payment signal trusts the webhook to send only payments that clear the overdue amount (partial payments aren't modelled yet).
- The worker opens a database connection per activity; a pool comes with load tests (P13).
