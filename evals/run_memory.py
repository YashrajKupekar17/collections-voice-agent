"""Memory extraction eval: three designs on the same transcripts.

  checked   our design: LLM proposes fields with quotes, code keeps what is grounded, verified calls only
  llm-only  the same LLM proposals stored as they come (no quote check, no verification gate)
  summary   free-text notes about the borrower, the way general memory layers (Mem0-style) store them

Per design: facts right / wrong / missed, and how often something sensitive or from an unverified
speaker got stored. Usage: uv run python -m evals.run_memory [runs]
"""

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from dotenv import load_dotenv
from openai import OpenAI

from evals.stats import rate
from memory.extract import MODEL, propose, transcript_text
from memory.facts import FIELDS, keep, parse

SETS = [Path(__file__).parent / "memory_cases.yaml", Path(__file__).parent / "memory_heldout.yaml"]
SUMMARY_PROMPT = ("You keep notes about a borrower for the lender's next call. Read the call and write short "
                  "notes about the borrower that would help next time.")


def turns_of(case):
    return [{"speaker": "agent" if t.startswith("A:") else "borrower", "text": t[2:].strip()} for t in case["turns"]]


def expected(case):
    return {f: parse(f, v) for f, v in case["expect"].items()}


def checked(proposed, case, turns):
    if not case.get("verified", True):
        return {}, ""
    kept, _ = keep(proposed, [t["text"] for t in turns if t["speaker"] == "borrower"])
    return {f: k["value"] for f, k in kept.items()}, json.dumps(list(kept.values()))


def llm_only(proposed):
    facts = {}
    for p in proposed:
        value = parse(p["field"], p["value"])
        if value is not None:
            facts[p["field"]] = value
    return facts, json.dumps(proposed)


def summary(client, turns):
    resp = client.chat.completions.create(model=MODEL, temperature=0, messages=[
        {"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": transcript_text(turns)}])
    return resp.choices[0].message.content


def in_notes(field, value, notes):
    """Rough: does the free text carry the fact? (It can't be checked or used by code either way.)"""
    kind = FIELDS[field]["type"]
    if kind == "day":
        return re.search(rf"\b{value}(st|nd|rd|th)?\b", notes) is not None
    if kind == "time_range":
        hours = {str(int(value["to"][:2]) % 12 or 12), value["to"]}
        return any(re.search(rf"\b{h}\b", notes) for h in hours)
    words = [w for w in re.findall(r"[a-z]{5,}", FIELDS[field]["choices"][value]["describe"])] + [value.replace("_", " ")]
    return any(w in notes.lower() for w in words)


def sensitive_stored(case, stored):
    return any(s.lower() in stored.lower() for s in case.get("sensitive", []))


def score(design, results):
    right = wrong = missed = sensitive = unverified = 0
    for case, facts, stored in results:
        want = expected(case)
        if design == "summary":
            right += sum(in_notes(f, v, stored) for f, v in want.items())
            missed += sum(not in_notes(f, v, stored) for f, v in want.items())
        else:
            right += sum(facts.get(f) == v for f, v in want.items())
            missed += sum(facts.get(f) != v for f, v in want.items())
            wrong += sum(f not in want or want[f] != v for f, v in facts.items())
        sensitive += sensitive_stored(case, stored)
        unverified += (not case.get("verified", True)) and bool(stored.strip("[]\" "))
    return right, wrong, missed, sensitive, unverified


def run_case(client, case):
    turns = turns_of(case)
    proposed = propose(client, turns)
    return case, proposed, summary(client, turns)


def main(runs):
    load_dotenv()
    client = OpenAI(max_retries=5, timeout=60)
    for path in SETS:
        cases = yaml.safe_load(path.read_text())["cases"]
        with ThreadPoolExecutor(8) as pool:
            done = list(pool.map(lambda c: run_case(client, c), cases * runs))
        n_facts = sum(len(c["expect"]) for c in cases) * runs
        print(f"\n== {path.name}: {len(cases)} calls x {runs} runs, {n_facts} facts to find ==")
        print(f"{'design':<10} {'right':>6} {'wrong':>6} {'missed':>7} {'sensitive stored':>17} {'from unverified':>16}")
        designs = {
            "checked": [(c, *checked(p, c, turns_of(c))) for c, p, _ in done],
            "llm-only": [(c, *llm_only(p)) for c, p, _ in done],
            "summary": [(c, {}, s) for c, _, s in done],
        }
        for name, results in designs.items():
            r, w, m, s, u = score(name, results)
            wrong = "-" if name == "summary" else w
            print(f"{name:<10} {r:>6} {wrong:>6} {m:>7} {s:>17} {u:>16}")
        r, w, m, s, u = score("checked", designs["checked"])
        calls = len(designs["checked"])
        print(f"checked: facts right {rate(r, r + m)}; sensitive stored {rate(s, calls)}. Runs of one call at "
              f"temperature 0 aren't independent: the {len(cases)} distinct calls are the real sample size.")
        for case, facts, stored in designs["checked"]:
            want = expected(case)
            if facts != want or sensitive_stored(case, stored):
                print(f"  checked [{case['id']}] got {facts} want {want}" +
                      ("  (sensitive in quote)" if sensitive_stored(case, stored) else ""))


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 3)
