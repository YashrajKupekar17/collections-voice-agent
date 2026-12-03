# Releasing a change to the agent

A release is everything that changes what the agent does: the prompt and tools, the model snapshot, the rules, the policy corpus, the memory fields, the reply-check and audit prompts, and the code. `uv run python -m ops.release` prints the current release IDs and what went into them. Every call records the release that handled it (attempt.versions).

## 1. Describe the candidate
In `ops/releases.yaml`, set `canary:` to the new agent and model; keep `canary_percent: 0`. If the change is for a specific problem, add a scenario for it to `evals/scenarios.yaml` and list it under `required_scenarios` in `ops/gate.yaml`.

## 2. Write down the acceptance rule
`ops/gate.yaml`, before running anything. Don't change it after seeing results.

## 3. Offline gates
- `uv run pytest -q`
- `uv run python -m evals.run_guardrails --held-out` (all violations blocked, false blocks not up)
- `uv run python -m evals.run_evals --k 3 --release canary` (~$4-5 with the reply check), then
  `uv run python -m ops.gate evals/results/<stable>.json evals/results/<canary>.json --tests`. Must print PASSED.

## 4. Shadow replay
`uv run python -m ops.shadow evals/results/<recent>.json --release stable` gives the noise floor (the same release decides the same outcome ~83% of the time); then `--release canary`. Read every call where the outcome or escalations differ. A canary well below the floor, or any new escalation miss, stops here.

## 5. Canary
Set `canary_percent: 20`. Calls pick it up at once; a borrower stays with one release. Each day: `uv run python -m ops.canary`.
- HOLD: not enough calls yet (about 2,300 answered calls per release to see a 1% -> 2% rise in failed calls; ~3 days at 20% for a 10,000-account campaign).
- PROCEED: go to 50%, then 100%, checking again at each step.
- ROLLBACK: see below.

## Rollback
Set `canary_percent: 0` in `ops/releases.yaml`. The next call uses stable; no restart or redeploy. Roll back on any confirmed high-severity audit finding on a canary call, a canary failed-call rate above twice stable's, or any SLO's error budget spent (`uv run python -m ops.slo`), which stops all releases.

## Promote
When the canary is at 100% and holding: copy it to `stable:`, set `canary: null`, `canary_percent: 0`.
