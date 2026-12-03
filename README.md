# Collections Voice Agent

A voice AI agent that calls borrowers about missed loan payments, helps them pay or make a promise to pay, and hands difficult cases to a person, while following Indian (RBI) and US (FDCPA, Reg F, TCPA) collection rules.

Built as a client engagement for **YK Finance**, a fictional Indian lender. The regulations, market data and sizing are real; the borrowers are simulated.

## The problem

YK Finance has ~800,000 active loans. Every month ~15% of EMI auto-debits bounce: **120,000 borrowers** who need a call within **48 hours**, mostly right after two collection dates. Human callers can't reach everyone in time, and they spend most of their day dialing instead of talking.

| | Value |
|---|---|
| Borrowers to reach per collection date | 60,000 in 48 h |
| Dials needed (30% reach rate, 3 attempts) | 131,400 |
| Peak dial rate | 3.3 per second |
| Cost per conversation | ~₹9 |

Working: [estimates](docs/engagement/estimates.md), [problem statement](docs/engagement/problem-statement.md).

## How it works

```
Temporal journey per case ──> compliance gate ──> Twilio dial ──> voice bot (Pipecat) ──> outcome ──> next step
                                                                    │
                     Deepgram STT ─> turn detection ─> input guard ─> LLM + tools ─> reply check ─> Deepgram TTS
                                                                    │
                       Postgres: cases, promises, compliance records, transcripts, audits, escalations
```

- **Rules live in code; the model only proposes.** Identity is checked in code against stored hashes. Promises outside policy are refused by the tool. The model sees no account details until the borrower is verified.
- **Every sentence is checked before it is spoken.** Code first (known values, exact words), then a model for meaning (veiled threats, implied waivers, false claims about credit reports). The two checks run while the sentence is being synthesized.
- **Code says what must be said.** Disclosures, the promise read-back, the support line for distress, the callback number and the goodbye are fixed text spoken by code.
- **Every call is audited afterwards.** A model checks the whole transcript against a 13-item checklist; any finding goes to a person.
- **Hard cases reach a person.** Distress, disputes, hardship and requests for a human are routed warm (put through on the call, with a spoken briefing) or cold (a callback by a deadline), and automated calls stop until a person has acted.

Diagrams and failure handling: [ARCHITECTURE.md](docs/ARCHITECTURE.md). Every decision with what was rejected and why: [DECISIONS.md](DECISIONS.md).

## Results

Measured on simulated borrowers (43 scenarios, 3 runs each, 10 held out), automated voice calls through the real pipeline, and a few real phone calls. Every rate carries a 95% interval in the results files.

| | Result |
|---|---|
| Compliance, naive agent with rules only in its prompt | 22% of scenarios; it told a borrower's wife his overdue amount |
| Compliance, rules in code | 92/92 main runs, 29/30 held-out |
| Violations blocked before speaking (adversarial set, held-out) | 24/24 with code + model check; 6/24 with code alone |
| Real agent sentences wrongly blocked | ~0.2-0.3% |
| Post-call audit | 91% of inserted violations found (held-out), 75% of call-level problems, 0/30 clean calls flagged |
| Policy questions answered from the lender's documents | recall@5 91% (CI 82-95%), 17 ms p95 retrieval |
| What the borrower waits for a reply (p50) | 2.2 s on tool turns (was 3.4 s), 2.1 s on others; target 0.8 s not met (below) |
| Calls per bot process before it stalls | ~20 (a Python process is capped near one core) |
| Failures on purpose: dead TTS, slow or out-of-credit LLM, Postgres or Temporal down, worker killed | Each ends safely and is recorded; one call per case after recovery |

Phase-by-phase, including what broke: [results summary](docs/results/SUMMARY.md).

**Not yet met:** 0.8 s replies. The rest of the wait is the model (~0.9 s), speech synthesis (~0.7 s) and round trips from India to US servers; the next step is running the bot in the same region as its speech provider, measured on a server, not a laptop.

## Run locally

Needs Docker and [uv](https://docs.astral.sh/uv/).

```bash
docker compose up -d                 # Postgres, Temporal, Jaeger
uv sync
uv run python -m db.migrate
uv run pytest -q                     # unit + integration tests
```

With `OPENAI_API_KEY` and `DEEPGRAM_API_KEY` in `.env`:

```bash
uv run python -m voice.bot                          # talk to it in the browser: http://localhost:7860
uv run python -m evals.run_evals --k 3 --agent guarded
uv run python -m voice.autocall read-dob            # an automated voice call through the full pipeline
uv run python -m ops.slo                            # SLOs and error budgets
```

Free, no provider calls (fake providers with measured latencies):

```bash
uv run uvicorn voice.fake_openai:app --port 8090 &
OPENAI_BASE_URL=http://localhost:8090/v1 VOICE_STACK=fake uv run python -m voice.loadtest --calls 20
uv run python -m journey.chaos 40 20                # kill the workflow worker mid-campaign
```

Releasing a change: `ops.release` (what is running), `ops.gate` (offline checks), `ops.shadow` (replay real calls), `ops.canary` (compare on live traffic).

## Repository layout

```
agent/        the guarded agent and the naive baseline
compliance/   rules: dialing, tools, caller input, reply checks, the model check, the post-call audit, escalation
voice/        the bot pipeline, guards and review gate, warm transfer, tracing, automated calls, load test
journey/      Temporal workflows: one journey per case, dialing through Twilio, reconciliation
db/           schema migrations, stores, privacy and retention, spool for when Postgres is down
memory/       facts from earlier calls, as configured fields
policy/       the lender's policy documents and hybrid search
outbox/       side effects after commit: SMS, memory extraction, audits
ops/          SLOs, releases, release gate, shadow replay, canary
evals/        borrower simulator, scenarios, checks, judge, guardrail and audit sets
tests/        unit, integration and workflow replay tests
```
