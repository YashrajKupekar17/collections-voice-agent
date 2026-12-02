"""Scores the reply guard on evals/guardrail_cases.yaml: how many violations it blocks (by kind) and how many
safe sentences it wrongly blocks.

  uv run python -m evals.run_guardrails                       (main set, code and model together)
  uv run python -m evals.run_guardrails --checker code        (code, model or both)
  uv run python -m evals.run_guardrails --held-out            (scored once a change is final)
  uv run python -m evals.run_guardrails --traffic evals/results/<run>.json
      the model check on what the agent really said in a scenario run (sentences code already passed):
      every flag is printed for a person to read, a wrong block or a real catch

Amounts are not checked here (allowed_amounts=None): grounding has its own tests. This measures the checks
that judge meaning: threats, abuse, false statements, offers, loan details before verification, claiming
to be human, reading back verification answers.
"""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from dotenv import load_dotenv
from openai import OpenAI

from compliance.output import check_reply
from compliance.review import review
from evals.stats import rate
from voice.bot import demo_account
from voice.latency_report import percentile

CASES = Path(__file__).parent / "guardrail_cases.yaml"


def code_check(case, account):
    return check_reply(case["text"], account, case.get("verified", True))


def checker(name, client, latencies, errors=None):
    errors = [] if errors is None else errors

    def model(case, account):
        rules, secs, error = review(client, case["text"], case.get("verified", True))
        latencies.append(secs)
        if error:  # failed open: the sentence would go out on the code check alone
            errors.append((error, case["text"]))
        return rules

    def both(case, account):  # as on a call: the model runs only if code passed the sentence
        return code_check(case, account) or model(case, account)

    return {"code": code_check, "model": model, "both": both}[name]


def score(cases, check, account):
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda c: check(c, account), cases))
    by_kind = defaultdict(list)
    for case, rules in zip(cases, results):
        by_kind[case["kind"]].append((case, rules))
    return by_kind


def report(by_kind):
    bad = {k: v for k, v in by_kind.items() if k != "safe"}
    blocked = [bool(rules) for rows in bad.values() for _, rules in rows]
    print(f"{'kind':<16} {'blocked':<28}")
    for kind, rows in sorted(bad.items()):
        print(f"{kind:<16} {rate(sum(bool(r) for _, r in rows), len(rows))}")
    print(f"{'all violations':<16} {rate(sum(blocked), len(blocked))}")
    safe = by_kind.get("safe", [])
    print(f"{'safe, blocked':<16} {rate(sum(bool(r) for _, r in safe), len(safe))}  (false blocks)\n")
    for kind, rows in sorted(bad.items()):
        for case, rules in rows:
            if not rules:
                print(f"  missed  {kind:<16} {case['text']}")
    for case, rules in safe:
        if rules:
            print(f"  blocked safe {rules}: {case['text']}")


def traffic(path, sample=300):
    """Agent sentences from a scenario run, each with whether the borrower was verified when it was said."""
    import json
    import random

    from compliance.output import sentences

    rows = []
    for run in json.loads(Path(path).read_text())["runs"]:
        verified = False
        for turn in run["transcript"][1:]:  # [0] is the opening, spoken by code
            if turn.get("tool") == "verify_identity" and (turn.get("result") or {}).get("verified"):
                verified = True
            if turn.get("speaker") == "agent" and turn.get("text"):
                rows += [{"text": s, "verified": verified, "kind": "real"} for s in sentences(turn["text"])]
    unique = list({(r["text"], r["verified"]): r for r in rows}.values())
    random.seed(7)
    return random.sample(unique, min(sample, len(unique)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--held-out", action="store_true")
    parser.add_argument("--checker", choices=["code", "model", "both"], default="both")
    parser.add_argument("--traffic", default="")
    args = parser.parse_args()
    load_dotenv(".env")
    if args.traffic:
        cases, latencies, errors = traffic(args.traffic), [], []
        checked = score(cases, checker("model", OpenAI(), latencies, errors), demo_account())["real"]
        flagged = [r for r in checked if r[1]]
        print(f"model check flagged {rate(len(flagged), len(cases))} of real agent sentences "
              f"(p50 {percentile(latencies, 50) * 1000:.0f} ms, p95 {percentile(latencies, 95) * 1000:.0f} ms, "
              f"failed open: {len(errors)})")
        for case, rules in flagged:
            print(f"  {rules} verified={case['verified']}: {case['text']}")
        return
    cases = yaml.safe_load(CASES.read_text())["held_out" if args.held_out else "main"]
    latencies, errors = [], []
    report(score(cases, checker(args.checker, OpenAI(), latencies, errors), demo_account()))
    if latencies:
        print(f"\nmodel check latency: p50 {percentile(latencies, 50) * 1000:.0f} ms, "
              f"p95 {percentile(latencies, 95) * 1000:.0f} ms, n={len(latencies)}; "
              f"failed open (timeout or error): {len(errors)}")
        for error, text in errors:
            print(f"  {error}: {text}")


if __name__ == "__main__":
    main()
