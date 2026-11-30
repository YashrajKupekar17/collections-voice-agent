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

## Milestone: a real call (2026-11-30)

The workflow placed a real Twilio call to a phone (trial account), passing its attempt ID as a stream parameter. The voice bot ran the call and wrote its outcome to that attempt; the dial activity, heartbeating, saw it and returned.

| Step | Recorded |
|---|---|
| Gate | allowed (10:40 IST) |
| Dial `case-122-call-1` | Twilio call SID saved on the attempt; call lasted ~2 min |
| Call | verified on the second try (the first `verify_identity` was empty and didn't count), promise read back by code, borrower said yes |
| Postgres | attempt ENDED / PTP; promise ₹5,000 on 2 Dec by link, pending; case PROMISED; payment-link SMS job queued |
| Follow-up | Temporal timer to 3 Dec 00:00 UTC, the day after the promised date, then the promise check |

The timer fires at midnight UTC (5:30 AM in India). The check should run at the end of the promised day in the borrower's time zone; small fix, open.

## Found while building

- **A dead worker would have held calls for 15 minutes.** Temporal notices a lost activity only when its timeout expires, and a dial's timeout must cover a long call. The dial now heartbeats every 0.5 s during a call; when heartbeats stop for 10 s, Temporal retries it on another worker. Most of the ~17-20 s recovery is that 10 s.
- **Two clocks.** Attempt rows took Postgres's clock while the gate counted with the workflow's clock, so in tests (where workflow time jumps ahead) the daily count was wrong. Attempts now record the workflow's time. In production both clocks agree; the fix makes it explicit.

## Limits and open items

- Real calls (`journey/telephony.py`) are tested once, by hand, plus unit tests with a stand-in Twilio API. The agent's facts on a journey call still come from the demo account; loading any borrower from the database (with hashed DOB and PIN checks) comes later.
- A crash between Twilio accepting a call and our write of its SID leaves the retry nothing to look up; it records CALL_FAILED while the call may ring. The bot still writes the real outcome if the borrower answers.
- The kill test kills the worker, not Temporal or Postgres. Those are P13 chaos tests.
- One case per workflow with up to 12 rounds; the payment signal trusts the webhook to send only payments that clear the overdue amount (partial payments aren't modelled yet).
- The worker opens a database connection per activity; a pool comes with load tests (P13).
