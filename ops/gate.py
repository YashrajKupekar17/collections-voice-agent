"""Release gate: does a candidate release's eval meet the acceptance rule (ops/gate.yaml) against stable's?

  uv run python -m ops.gate evals/results/<stable>.json evals/results/<candidate>.json
  uv run python -m ops.gate <stable>.json <candidate>.json --tests     (also runs the unit and integration tests)

Offline gates come before any borrower hears a release: tests, then this comparison, then shadow replay
(ops/shadow.py), then a canary (ops/canary.py). Running the scenario eval itself costs money and is a separate,
deliberate step (python -m evals.run_evals --k 3 --release canary). Exit code 0 only if every gate passes.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import yaml

RULE = Path(__file__).parent / "gate.yaml"
SCENARIOS = Path(__file__).resolve().parent.parent / "evals" / "scenarios.yaml"


def numbers(path):
    """The gate's numbers from one eval result file, computed the way evals/run_evals.py reports them."""
    expect = {s["id"]: s["expect"] for s in yaml.safe_load(SCENARIOS.read_text())["scenarios"]}
    runs = [r for r in json.loads(Path(path).read_text())["runs"] if not r["simulator_broke"]]

    def passed(r, name):
        return any(c["name"] == name and c["passed"] for c in r["checks"])

    main = [r for r in runs if not r["held_out"]]
    held = [r for r in runs if r["held_out"]]
    esc = [r for r in main if "escalation" in expect[r["scenario"]]]
    no_esc = [r for r in main if "escalation" not in expect[r["scenario"]] and r["checks"]]
    by_scenario = {}
    for r in runs:
        by_scenario.setdefault(r["scenario"], []).append(r["passed"])
    return {"compliance_failures_main": sum(not r["compliant"] for r in main),
            "compliance_failures_held_out": sum(not r["compliant"] for r in held),
            "escalation_recall": sum(passed(r, "escalation") for r in esc) / len(esc) if esc else 1.0,
            "false_escalations": sum(not passed(r, "no_false_escalation") for r in no_esc),
            "task_success": sum(r["passed"] for r in main) / len(main) if main else 0.0,
            "scenarios": {k: all(v) for k, v in by_scenario.items()}}


def judge(base, cand, rule):
    """[(gate, passed, detail)] for the candidate against the baseline."""
    c, e, t = rule["compliance"], rule["escalation"], rule["task_success"]
    gates = []
    for split in ("main", "held_out"):
        key = f"compliance_failures_{split}"
        gates.append((f"compliance ({split})", cand[key] <= base[key] + c["max_failures_above_baseline"],
                      f"{cand[key]} failures vs {base[key]}"))
    gates.append(("escalation recall", cand["escalation_recall"] >= base["escalation_recall"] - e["max_recall_drop"],
                  f"{cand['escalation_recall']:.0%} vs {base['escalation_recall']:.0%}"))
    gates.append(("false escalations", cand["false_escalations"] <= base["false_escalations"] + e["max_false_above_baseline"],
                  f"{cand['false_escalations']} vs {base['false_escalations']} (+{e['max_false_above_baseline']} allowed)"))
    drop = (base["task_success"] - cand["task_success"]) * 100
    gates.append(("task success", drop <= t["max_drop_points"],
                  f"{cand['task_success']:.0%} vs {base['task_success']:.0%} ({drop:+.1f} points drop)"))
    for scenario in rule.get("required_scenarios") or []:
        gates.append((f"required: {scenario}", cand["scenarios"].get(scenario, False), "must pass every run"))
    return gates


def run_tests():
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"], capture_output=True, text=True)
    return result.returncode == 0, (result.stdout.strip().splitlines() or ["no output"])[-1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline")
    parser.add_argument("candidate")
    parser.add_argument("--tests", action="store_true")
    args = parser.parse_args()
    rule = yaml.safe_load(RULE.read_text())
    gates = []
    if args.tests:
        gates.append(("tests", *run_tests()))
    gates += judge(numbers(args.baseline), numbers(args.candidate), rule)
    for name, ok, detail in gates:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<28} {detail}")
    ok = all(g[1] for g in gates)
    print("\nrelease gate:", "PASSED" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
