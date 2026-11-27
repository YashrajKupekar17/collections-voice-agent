# P6 result: promises in Postgres, outbox for side effects

Date: 2026-11-27. Design: D-018.

## What a call writes

| When | Rows, one transaction each |
|---|---|
| Call starts | `attempt` (status IN_CALL) |
| Borrower says yes to the read-back | `promise` + `outbox` job for the payment-link SMS + case moved to PROMISED + `case_event` |
| Call ends | `attempt` outcome and end time (DROPPED if the call ended without one) |
| After the call (outbox worker) | payment link created once per promise, SMS sent, job marked done |

If the promise can't be saved, the agent doesn't confirm it. Code tells the borrower we'll send a message and ends the call as SYSTEM_FAILURE.

## Duplicate tests (target 0)

| Test | Promises | Payment links | SMS |
|---|---|---|---|
| Same promise saved twice | 1 | 1 | 1 |
| Model asks for a saved promise again | 1 | 1 | 1 |
| Worker crashes after sending, before marking done | 1 | 1 | **2** (same link) |
| Outbox insert fails mid-transaction | 0 (rolled back) | 0 | 0 |
| SMS provider down once | 1 | 1 | 1 (on the retry) |

The second SMS after a crash is the accepted cost of at-least-once delivery. It carries the same link, so the borrower can't pay twice. The crash is simulated in the test process; a killed-process test belongs to P13.

## End to end on the voice pipeline

Four automated voice calls with Postgres on: 4 attempt rows with the right outcomes (3 PTP, 1 THIRD_PARTY), 3 promises, 3 outbox jobs. One worker run sent 3 SMSes with 3 different links; a second run sent nothing.

## Bugs found while wiring it

- **A left-open transaction froze every call.** `migrate()` left a read open, so `conn.transaction()` became a savepoint that never committed. The next call's insert waited on that lock, and because the database call is synchronous, the wait blocked the event loop and every call in the process. Fix: autocommit connections (each `transaction()` block is a real transaction), plus `statement_timeout` 2 s and `lock_timeout` 1 s so a database stall fails the save instead of freezing calls.
- **Tests wiped the dev database.** Integration tests drop and recreate the schema; they now use their own `yk_test` database.
- **A misheard year used up a verification attempt.** STT heard "nineteen ninety two" as "Nike 92", and the model passed `0000-05-05`. A date of birth must now be a real date between 1900 and today, or the attempt doesn't count.

## Open

- One case can hold several pending promises (seen when the four demo calls shared a case). A new promise should replace the pending one: promise lifecycle, P7.
- Database calls are synchronous inside the voice bot's event loop. The timeouts bound the damage to about 2 s per call; an async driver removes it.
- "Okay." as its own turn was taken as a yes to "shall I connect you to a human?" (a false escalation). Same turn-splitting problem as P5.
