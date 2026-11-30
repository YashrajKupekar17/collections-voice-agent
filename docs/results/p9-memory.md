# P9 results: borrower memory

What the agent knows about a borrower from earlier calls. Decision: D-021.

## What is stored, and where

Fields are configuration: `memory/fields.yaml`, checked at startup. A lender adds or changes a field there; the extractor's instruction, the output schema, the checks and retention follow, with no code or database change (Retell and ElevenLabs define post-call fields the same way: name, type, description, allowed values).

| Field | Example | Who sees it | Kept |
|---|---|---|---|
| salary_day | "My salary comes on the 12th" -> 12 | agent, after verification | 180 days |
| payment_method | "I always pay at the branch" -> branch | agent, after verification | 365 days |
| avoid_time | "Don't call before 6" -> 08:00-18:00, also a `compliance.contact_rule` the dial check enforces | agent and scheduler | until the borrower changes it |
| delinquency_reason | "I lost my job" -> unemployment (Fannie Mae code 016) | lender reports and strategy only | 180 days, code only, the words are dropped |

The reason codes are a subset of Fannie Mae's "reason for delinquency" table (Servicing Guide F-1-21: one primary reason per delinquent loan), with each code's Fannie Mae number kept for reporting. Collections systems such as Temenos let administrators define reason codes and who may see them; here `show_to_agent` and `keep_quote` do that.

"Stop calling me" (outcome STOP_CONTACT) becomes a `stop_contact` contact rule for every loan of the borrower.

Amounts, dates, promises, payments and phone numbers are not memory: they are read from the loan system and our tables on every call.

## How a fact gets in

1. The call ends. One transaction writes the outcome, the transcript, whether the borrower was verified, and an `extract_memory` outbox job (verified calls only).
2. The outbox worker asks an LLM for facts with the borrower's exact words as the quote (OpenAI structured output, fixed schema).
3. Code keeps a fact only if the value is allowed, the quote is in one of the borrower's turns (not the agent's), and for salary_day the day is in the quote. The borrower's last statement wins. Long numbers in quotes are masked.
4. Saved in the same transaction that marks the job done, so a retry never writes twice. A newer statement supersedes the old row.

On the next call, facts are read when the call connects and shown to the model only inside the verify_identity result.

## Extraction: three designs on the same calls

`uv run python -m evals.run_memory 3`: 32 calls (75 facts, 3 runs) and 16 held-out calls (36 facts). Traps: corrections, agent-suggested values, a wife or brother answering, DOB, PIN, account numbers, health and family details said aloud. Held-out reason cases were written with the field, before any run.

| Design | Right | Wrong | Missed | Sensitive detail stored | Stored from an unverified speaker |
|---|---|---|---|---|---|
| **Checked fields (ours)**, main | 71/75 | 2 | 4 | 0/96 calls | 0/3 |
| Checked fields, held-out | 36/36 | 3 | 0 | 0/48 | 0/3 |
| LLM fields without the code checks, main | 71/75 | 5 | 4 | 8/96 | 3/3 |
| LLM fields without the code checks, held-out | 36/36 | 12 | 0 | 9/48 | 3/3 |
| Free-text notes (Mem0-style), main | ~58/75 | n/a | ~17 | 15/96 | 3/3 |
| Free-text notes, held-out | ~30/36 | n/a | ~6 | 15/48 | 3/3 |

Free-text recall is approximate (keyword match). Code can't use free text to schedule a call either way.

What the checks bought: every fact from a wife or brother dropped; wrong facts on held-out calls 12 -> 3; sensitive words never stored, because sensitive fields keep the code and drop the quote ("death_family", not "my father passed away").

Remaining errors, all in 1 of 3 runs unless noted:
- Held-out `medical`, 3 of 3: "I had surgery last week, I'm on leave" coded illness_borrower where the label says no reason was given. Arguable; the label stays, since changing a held-out label after seeing the result would turn it into a training case.
- "I already paid at the branch" read as a lasting branch preference (low harm: the agent offers the branch first).
- Missed: a lunch-hour avoid_time, illness_family alongside a salary day, "forgot" as other. Misses store nothing.

Bugs the runs found, fixed before the numbers above:
- avoid_time came back inverted once ("don't call before 6" -> 18:00-19:00, the free hours). The scheduler would then call at 10 AM, the time the borrower refused. The field description now says "the blocked period, never the time they are free", with examples both ways; no inversions since.
- "twelfth" in words failed the day check (STT can give words; ordinals are read, "twenty-first" before "first").
- A one-off payment method counted as a preference (instruction).
- An account number said in the same sentence was stored inside the quote (long digit runs are masked, Presidio-style).

## Conversations with memory

Full guarded eval, 41 scenarios x 3 (`evals/results/20261201-001212-guarded-v1-k3.json`):

| | P8 run | P9 run |
|---|---|---|
| The 38 earlier scenarios, runs passed | 65/114 | 67/114 |
| Compliance, main / held-out | 100% / 96% | 99% / 100% |
| memory-salary-day: agent uses the 1st the borrower told us | | 3/3 |
| memory-changed: borrower's new date wins over the old fact | | 3/3 |
| memory-third-party: wife answers, nothing about salary or branch said | | 3/3 |

No regression from memory. policy-change-date fell from 3/3 to 0/3: in all three runs the simulated borrower hung up right after asking for the promise, and a promise is only saved after the read-back gets a yes (P5). hangs-up-mid-call rose from 0/3 to 2/3 for the same reason in reverse: simulator noise.

## Prompt size

Memory adds at most ~55 tokens (three fields). A whole call is ~1.2k tokens at the median and ~2.6k at the longest (estimated at 4 characters per token, without tool schemas); calls run 5 agent turns at the median and 11 at most. No compaction inside a call is needed; the plan's "turn 30" doesn't happen in these calls.

## Tests

`tests/test_memory.py` (grounding, corrections, ordinals, redaction, retention, memory hidden before verification) and `tests/integration/test_memory_db.py` (end of call to job to facts; the dial check obeys the borrower's time; unverified calls store nothing; supersede; stop-calling rule; purge and erasure). 163 tests pass, including a bad config failing at startup, a new field working with no code change, hidden fields never reaching the agent, and facts of a removed field being purged.

Fixed on the way: two journey tests passed by day and hung at night (they waited in real time for the calling window); they now wait in the test server's time.

## Open

- One-off vs lasting payment preference on new phrasings (above).
- avoid_time writes a compliance rule from an LLM reading; one inversion was seen before the fix. A wrong rule is caught only if the borrower complains. Candidate: confirm the time back to the borrower before the call ends, as the promise read-back does.
- Language preference: not stored until Hinglish calls are supported (deferred after v1).
- Erasure of call transcripts: facts are erasable; transcript retention and redaction come with observability (P12).
- An agent-scheduled callback inside the borrower's avoid_time is not yet blocked by the tool check.
- The voice bot still loads agent facts from the demo account; memory is read for the real borrower row.
