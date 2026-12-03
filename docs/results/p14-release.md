# P14 result: releases, gates, shadow and canary

- **Release ID** (ops/release.py): a hash of the agent's prompt and tools, the model snapshot, rules, policy corpus, memory fields, reply-check and audit prompts and models, and the code commit. Stamped on every call. An uncommitted code change shows as `-dirty` and changes the ID.
- **Release gate** (ops/gate.py, rule in ops/gate.yaml): replayed on the P10 and P11 decisions it reaches the same verdicts: gpt-5.4-nano FAILED (main compliance 2 vs 1), gpt-5.4-mini FAILED (false escalations 10 vs 4, 3 allowed), the reply-check release PASSED every gate.
- **Shadow replay** (ops/shadow.py): the recorded borrower's turns said again to a release in text. Noise floor, the stable release replayed on 30 of its own recorded calls: same outcome 25/30 (83%, CI 66-93%), same escalations 29/30 (97%), same promises 29/30 (97%). A candidate is judged against this, not against 100%.
- **Canary** (ops/releases.yaml, ops/canary.py): a share of cases by a hash of the case ID, so a borrower stays with one release (20% share over 5,000 cases: within 17-23%). The SLO report splits by release. Detecting a rise in failed calls from 1% to 2% needs ~2,300 answered calls per release (95% confidence, 80% power): ~11 days at 5% for a 10,000-account campaign, ~3 days at 20%. A 50% canary on the fake stack stamped every call with its release; all 10 load-test calls share one demo borrower and stayed on stable; the check said HOLD (10 and 0 calls of 2,313 needed).
- **Rollback**: canary_percent 0 in ops/releases.yaml; the file is re-read when it changes, so the next call uses stable. Runbook: docs/runbooks/release.md.

Not done: the deployment on a server (per-core capacity and provider limits, parked from P10 and P13), and the final package.
