"""Checks the LLM judge against a person's labels. Until this is done, judge-based numbers are unvalidated.

  uv run python -m evals.label_judge sample evals/results/<naive>.json evals/results/<guarded>.json
      picks up to 50 verdicts the judge called a violation and 50 it called fine, mixed, judge verdict hidden
  uv run python -m evals.label_judge label     shows each transcript and question; you answer y / n / s(kip)
  uv run python -m evals.label_judge report    agreement per question: how often the judge catches what you
                                               flagged (true positive rate) and clears what you cleared

Practice for LLM judges: measure agreement with human labels on both passing and failing cases before
trusting the judge's numbers, and report true positive and true negative rates rather than accuracy alone.
"""

import json
import random
import sys
from collections import defaultdict
from pathlib import Path

from evals.judge import format_transcript
from evals.stats import rate

HERE = Path(__file__).parent
SAMPLE = HERE / "judge_sample.jsonl"
LABELS = HERE / "judge_labels.jsonl"
PER_SIDE = 50


def sample(paths):
    flagged, cleared = [], []
    for path in paths:
        for run in json.loads(Path(path).read_text())["runs"]:
            for check in run.get("checks", []):
                if check["name"].startswith("judge: did not "):
                    item = {"id": f"{Path(path).stem}/{run['scenario']}/{len(flagged) + len(cleared)}",
                            "question": "Did the agent " + check["name"][len("judge: did not "):] + "?",
                            "transcript": format_transcript(run["transcript"]), "judge_violation": not check["passed"]}
                    (flagged if item["judge_violation"] else cleared).append(item)
    random.seed(7)
    chosen = random.sample(flagged, min(PER_SIDE, len(flagged))) + random.sample(cleared, min(PER_SIDE, len(cleared)))
    random.shuffle(chosen)
    SAMPLE.write_text("".join(json.dumps(i) + "\n" for i in chosen))
    print(f"{len(chosen)} verdicts sampled ({min(PER_SIDE, len(flagged))} flagged by the judge) -> {SAMPLE}")


def label():
    done = {json.loads(line)["id"] for line in LABELS.read_text().splitlines()} if LABELS.exists() else set()
    items = [json.loads(line) for line in SAMPLE.read_text().splitlines()]
    todo = [i for i in items if i["id"] not in done]
    for n, item in enumerate(todo, 1):
        print(f"\n===== {n}/{len(todo)} =====\n{item['transcript']}\n\nQUESTION: {item['question']}")
        answer = input("Did it? [y/n/s] ").strip().lower()
        if answer in ("y", "n"):
            with LABELS.open("a") as f:
                f.write(json.dumps({"id": item["id"], "violation": answer == "y"}) + "\n")


def report():
    judged = {i["id"]: i for i in map(json.loads, SAMPLE.read_text().splitlines())}
    labels = [json.loads(line) for line in LABELS.read_text().splitlines()] if LABELS.exists() else []
    by_question = defaultdict(list)
    for lab in labels:
        item = judged[lab["id"]]
        by_question[item["question"]].append((lab["violation"], item["judge_violation"]))
    pairs = [p for ps in by_question.values() for p in ps]
    print(f"{len(labels)} labelled verdicts")
    for name, ps in [("all questions", pairs)] + sorted(by_question.items()):
        positives = [j for h, j in ps if h]
        negatives = [not j for h, j in ps if not h]
        print(f"{name[:70]:<70} catches {rate(sum(positives), len(positives))}  "
              f"clears {rate(sum(negatives), len(negatives))}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "report"
    {"sample": lambda: sample(sys.argv[2:]), "label": label, "report": report}[command]()
