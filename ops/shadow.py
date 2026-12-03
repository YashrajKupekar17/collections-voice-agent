"""Shadow replay: real borrowers' turns, said again to a release, offline; what it decides is compared with what
happened. Twitter's Diffy diffed a new service against the old one on copies of real requests; a voice agent
can't run two releases on one call, so the borrower's recorded turns are replayed in text instead.

  uv run python -m ops.shadow evals/results/<run>.json --release stable --calls 30

Compared per call: the outcome, escalation reasons, the promises recorded, and the tools called. Run the
release that handled the recorded calls first: an LLM agent doesn't decide the same way twice, and that rate
of difference is the noise floor a candidate is judged against. The replayed borrower doesn't react to new
words; once a call diverges, later turns are less comparable, so the first point of divergence is reported.
Recorded calls here come from scenario runs; from production, verification answers are removed from stored
transcripts, so a replay has to reuse the recorded verification result instead of re-checking answers.
"""

import argparse
import json
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from dotenv import load_dotenv
from openai import OpenAI

from evals.runner import run_scenario
from evals.stats import rate
from ops.release import load

SCENARIOS = Path(__file__).resolve().parent.parent / "evals" / "scenarios.yaml"


def decisions(run):
    s = run["state"]
    tools = [t["tool"] for t in run["transcript"] if "tool" in t]
    promises = sorted(json.dumps(p["instalments"], sort_keys=True) for p in s["promises"])
    return {"outcome": s["outcome"], "escalations": sorted({e["reason"] for e in s["escalations"]}),
            "promises": promises, "tools": tools}


def first_difference(a, b):
    """Index of the first tool call that differs, or None if the sequences match."""
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return None if len(a) == len(b) else min(len(a), len(b))


def replay(client, run, scenarios, defaults, release):
    borrower = [t["text"] for t in run["transcript"] if t.get("speaker") == "borrower"]
    new = run_scenario(client, scenarios[run["scenario"]], defaults, release, replies=borrower,
                       account=run["account"], review=False)
    return decisions(run), decisions(new)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("recorded")
    parser.add_argument("--release", choices=["stable", "canary"], default="canary")
    parser.add_argument("--calls", type=int, default=30)
    args = parser.parse_args()
    load_dotenv(".env")
    stable, canary, _ = load()
    release = {"stable": stable, "canary": canary}[args.release]
    if release is None:
        raise SystemExit("no canary configured in ops/releases.yaml")
    data = yaml.safe_load(SCENARIOS.read_text())
    scenarios = {s["id"]: s for s in data["scenarios"]}
    runs = [r for r in json.loads(Path(args.recorded).read_text())["runs"]
            if not r["simulator_broke"] and "state" in r and r["scenario"] in scenarios]
    random.seed(5)
    runs = random.sample(runs, min(args.calls, len(runs)))
    client = OpenAI(max_retries=3, timeout=60)
    with ThreadPoolExecutor(6) as pool:
        pairs = list(pool.map(lambda r: replay(client, r, scenarios, data["default_account"], release), runs))

    same = Counter()
    for run, (old, new) in zip(runs, pairs):
        for key in ("outcome", "escalations", "promises"):
            same[key] += old[key] == new[key]
        if old["outcome"] != new["outcome"] or old["escalations"] != new["escalations"]:
            print(f"  {run['scenario']:<26} outcome {old['outcome']} -> {new['outcome']}, escalations "
                  f"{old['escalations']} -> {new['escalations']}, first tool difference at "
                  f"{first_difference(old['tools'], new['tools'])}")
    n = len(pairs)
    print(f"\nrelease {release.name} {release.id} replayed on {n} recorded calls")
    for key in ("outcome", "escalations", "promises"):
        print(f"same {key:<12} {rate(same[key], n)}")


if __name__ == "__main__":
    main()
