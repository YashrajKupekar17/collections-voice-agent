# P13 result: load and chaos

## How much load (Little's Law)

10,000 accounts called once a day between 8 AM and 7 PM: 0.25 calls a second. A call lasts 78 s on average (40% answered at ~150 s, 60% unanswered at ~30 s). Calls in progress = 0.25 x 78 ~ 20. Outbound campaigns peak at 2-3x the average (the morning wave, longer evening calls, retries), so the design target is 50 concurrent calls within the SLOs, tested to 100 to find the knee. Twilio's default of 1 new call a second is 4x the average rate.

## Phase A: our own system under load, providers faked (voice/loadtest.py)

Everything we own runs for real: Silero VAD and Smart Turn on real caller audio, the input guard with policy retrieval (local embeddings), the reply guard and the review gate, tool handling, Postgres writes. The providers are stand-ins with P10's measured latencies (voice/fake_openai.py for the LLM, reply check and moderation; voice/fakes.py for TTS; transcripts ~0.22 s after the caller stops). The fakes are calibrated: 3 calls gave turn waits of p50 2.0 s, p95 2.7 s, against ~2.2 s p50 on real calls. One machine: a laptop with 8 cores (4 performance), with Postgres, Temporal and Jaeger in Docker on it.

One process, calls starting over 20 s:

| Calls at once | Turn wait p50 / p95 | Turns within 3 s | Event-loop lag p95 | Process CPU (cores) | Calls completed |
|---|---|---|---|---|---|
| 10 | 1.87 / 2.61 s | 97.5% | 2 ms | 0.67 | 10/10 |
| 25 | 2.02 / 3.02 s (rerun: 3.35 s) | 93% (rerun: 90%) | 10-20 ms | 1.1-1.2 | 25/25 |
| 50 | - | - | 60-75 ms | 1.35 | 0/50 |
| 100 | - | - | 118 ms | 1.32 | 0/100 |

At 50 it is not a slowdown but a collapse: no call got past its first turn. Diagnosis, step by step:
- The fake OpenAI server stayed healthy (0.24 s to answer, 0-4% CPU), and received moderation requests (transcripts reached the input guard) but not one LLM request: the borrower's turn was never judged finished.
- The event loop was not blocked (a stack dump showed it idle-waiting), and its thread was 73% busy, but the process never used more than ~1.35 cores at 25 or 50 calls. Python runs one thread of Python at a time (the GIL); the rest is ONNX computing outside it. A process is capped near one core of Python work.
- Each call pushes a 20 ms audio frame through about a dozen Python processors 50 times a second in each direction, and Silero VAD runs on each: roughly 4-5% of a core per call, ~20-25 calls per core. Past that, frames queue faster than they are handled, voice detection falls behind and turns never end: a cliff, not a slope.
- Two processes of 25 calls each (50 total) also failed (turn waits p50 11-13 s): together they used 2-3.6 cores, all this laptop gave them beside Docker and the OS, and each got less than alone.

Also found: a stall of up to 2.7 s for every call in the process. Not the per-call models (Smart Turn and Silero load in 30-34 ms each, measured), but the policy-retrieval embedding model (~210 MB) that the first call loaded on the event loop. Fixed by loading it when the process starts, before any call (LiveKit's agent workers have a prewarm step for this), and building each call's pipeline in a worker thread.

What this means:
- One process holds ~20-25 calls on this hardware, and degrades sharply after. Calls per process must be capped below the cliff, with new calls refused or routed elsewhere when full, the way LiveKit's agent workers stop accepting jobs above a load threshold and run each job in its own process.
- Capacity scales with cores, not with one bigger process: ~20 calls per core, so the 50-call target needs ~3 dedicated cores plus headroom. To be confirmed on a server, without the test harness and Docker sharing the machine.

### Fixes, measured with the same harness

- **Admission control.** A dial already holds its Temporal worker slot for the whole call, so the dial worker's max_concurrent_activities caps calls in progress, but it defaulted to 50, twice what one bot process survives. It is now bot processes x calls per process (CALLS_PER_BOT, default 20), and each bot process refuses a call beyond its own cap as a safety net (one refused call instead of every call in the process stalling).
- **No stall when a call starts.** The embedding model now loads at process start; each call's pipeline is built in a worker thread.

| One process | Turns within 3 s | Turn wait p50 / p95 | Worst event-loop stall | Completed |
|---|---|---|---|---|
| 10 calls, before | 97.5% | 1.87 / 2.61 s | 2,654 ms | 10/10 |
| 10 calls, after | 97.5% | 2.06 / 2.77 s | 111 ms | 10/10 |
| 15 calls, after | 90% | 2.00 / 3.19 s | 274 ms | 15/15 |
| 20 calls, after | 93.8% | 2.02 / 3.03 s | 337 ms | 20/20 |

Between 10 and 20 calls the differences are within noise (60-80 turns a run, about +-7 points): up to the cap, the 3 s SLO is limited by the providers' own latency (the LLM's p95 alone is ~1.2 s), not by load. Hence 20 per process.

## Phase B: real providers under concurrency (not valid from a laptop)

10 automated calls at once through Deepgram and OpenAI (~$1.10). Deepgram's websockets failed ("1011 keepalive ping timeout", and asserts inside the websocket library's send path, which waits for a full send buffer): the test harness sends each caller as 16 kHz PCM, ~256 kbit/s, so ten calls were ~2.5 Mbit/s of upload from a home connection to US servers. The run measured the home uplink, not the providers; Twilio's phone audio is 8 kHz mu-law (64 kbit/s) and the bot runs in a data centre. Provider limits under concurrency have to be measured from a server (with the deployment and region move). The upload load should have been worked out before spending on the run.

It did expose a real gap: when the speech websockets failed, six calls went silent for four minutes. Only LLM errors had a failure path.

## Phase C: failures on purpose (fake providers with fault switches, one call per scenario)

| # | Failure | What happened first | Fix | After |
|---|---|---|---|---|
| C1 | TTS dies mid-call (no audio, no error) | The call carried on silently to PTP; the borrower heard nothing | Dead-air watchdog (voice/bot.py): no agent audio 10 s after the borrower's first pause, and they have been quiet 3 s: code says the technical-problem line and ends the call as SYSTEM_FAILURE; if that can't be heard either, hang up after 5 s; a call that ended but whose line stays open is hung up after 20 s. Repeated "hello?" doesn't reset the clock (the first version did, and never fired) | Watchdog fired ("no reply 15 s after the borrower stopped"), hung up, SYSTEM_FAILURE saved |
| C2 | LLM slower than the 4 s timeout | 13.4 s of silence before the apology: Pipecat's retry and the OpenAI client's own retry stacked | One try, no hidden retries; on the first timeout in a call code says "Sorry, just a moment." and tries once more; a second failure ends the call | Slow once: holding line at ~6 s, then a normal PTP. Always slow: holding line at 4.8 s, apology, SYSTEM_FAILURE |
| C3 | LLM returns 429 (out of credits) | Apology at once, SYSTEM_FAILURE | none needed | same |
| C4 | Postgres stops mid-call | The promise couldn't be saved and the borrower heard so, but the end-of-call record raised and was lost (outcome, transcript, escalations) | Store and forward (db/spool.py): retry 30 s, then write the record to a local file with an alert; the outbox worker replays it when Postgres is back. The save-failed line no longer promises an SMS nothing sends: it says a colleague will confirm, and an escalation makes that true | Borrower heard the save-failed line, SYSTEM_FAILURE; record spooled, replayed after restart: attempt ENDED with its 9 turns and turn waits |
| C5 | Temporal server stopped 15 s during a 40-journey campaign | All 40 journeys finished 11.5 s after it came back, one call per case | none needed | same; the worker kill -9 test still passes (20 calls in progress, one call per case) |

A lock timeout on the end-of-call write showed up twice in early C1 runs and not in later ones: every load-test call shares one demo case, so its row lock is contested in a way production (one case per call) is not. Open.

Still open: provider limits measured from a server; per-core capacity measured on a server without the harness and Docker on the same machine; dashboards and alerts on the SLIs; checking the LLM timeout by error type rather than its message; the shared-case lock timeout.
