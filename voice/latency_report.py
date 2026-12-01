"""Summarize per-stage latency from voice/results/latency.jsonl.

Usage: uv run python -m voice.latency_report [--stack deepgram|openai] [--turn smartturn|smartturn-short|flux]
           [--session ID] [--source autocall|live] [--model MODEL] [--since UNIX_TIME] [--fillers on|off]

Server side: from VAD noticing silence to the first bot audio leaving the pipeline, per stage.
Caller side (automated calls only): from the caller's last voiced audio to the bot's first audio played.
Both are split into turns with and without a tool call.
"""

import argparse
import json
from collections import defaultdict
from pathlib import Path

RESULTS = Path(__file__).parent / "results" / "latency.jsonl"


def percentile(values, p):
    values = sorted(values)
    k = (len(values) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", default="")
    parser.add_argument("--stack", default="")
    parser.add_argument("--turn", default="")
    parser.add_argument("--source", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--since", type=float, default=0)
    parser.add_argument("--fillers", choices=["on", "off"], default="")
    args = parser.parse_args()

    rows = [json.loads(line) for line in RESULTS.read_text().splitlines() if line.strip()]
    for r in rows:
        r.setdefault("stack", "openai")  # the first baseline was recorded before stacks were logged
        r.setdefault("turn_mode", "smartturn")
        r.setdefault("source", "live")
    rows = [r for r in rows if r["at"] >= args.since]
    if args.source:
        rows = [r for r in rows if r["source"] == args.source]
    if args.model:
        rows = [r for r in rows if r.get("model") == args.model]
    if args.fillers:
        rows = [r for r in rows if r.get("fillers") is (args.fillers == "on")]
    if args.session:
        rows = [r for r in rows if r["session"] == args.session]
    if args.stack:
        rows = [r for r in rows if r["stack"] == args.stack]
    if args.turn:
        rows = [r for r in rows if r["turn_mode"] == args.turn]
    cut_ins = [r for r in rows if r.get("kind") == "cut_in"]
    gaps = [r for r in rows if r.get("kind") == "caller_gap"]
    rows = [r for r in rows if r.get("kind") not in ("cut_in", "caller_gap")]
    turns = [r for r in rows if r["measured_from"] == "user_silence"]
    # Only the first client_connected record per session is the greeting. Later ones appear after a
    # tool call (no new user silence to anchor on) and span the whole call so far, so they're dropped.
    greetings, seen = [], set()
    for r in rows:
        # automated calls have no client connection: their client_connected record spans the whole call
        if r["measured_from"] == "client_connected" and r["session"] not in seen and r["source"] != "autocall":
            greetings.append(r)
            seen.add(r["session"])
    if not turns:
        print("no user turns recorded yet")
        return

    stages = defaultdict(list)
    for t in turns:
        per_turn = defaultdict(float)
        for c in t["contributions"]:
            owner = c["owner"].split("#")[0]  # DeepgramTTSService#3 -> one row per service, not per call
            per_turn[f"{c['label']} [{owner}]"] += c["secs"]
        for name, secs in per_turn.items():
            stages[name].append(secs)

    print(f"{len(turns)} turns from {len({t['session'] for t in turns})} sessions\n")
    print(f"{'stage':<60} {'p50 ms':>8} {'p95 ms':>8} {'n':>4}")
    for name, vals in sorted(stages.items(), key=lambda kv: -percentile(kv[1], 50)):
        print(f"{name:<60} {percentile(vals, 50) * 1000:>8.0f} {percentile(vals, 95) * 1000:>8.0f} {len(vals):>4}")
    totals = [t["total_secs"] for t in turns]
    print(f"{'TOTAL voice-to-voice (server side)':<60} {percentile(totals, 50) * 1000:>8.0f} "
          f"{percentile(totals, 95) * 1000:>8.0f} {len(totals):>4}")
    with_tool = [t["total_secs"] for t in turns if any(c["label"] == "LLM tool call" for c in t["contributions"])]
    without = [t["total_secs"] for t in turns if not any(c["label"] == "LLM tool call" for c in t["contributions"])]
    for name, vals in [("  turns with a tool call", with_tool), ("  turns without", without)]:
        if vals:
            print(f"{name:<60} {percentile(vals, 50) * 1000:>8.0f} {percentile(vals, 95) * 1000:>8.0f} {len(vals):>4}")
    llm_calls = [sum(c["label"] == "LLM inference" for c in t["contributions"]) for t in turns]
    print(f"LLM inferences per turn: mean {sum(llm_calls) / len(llm_calls):.2f}, max {max(llm_calls)}")
    measured = [g for g in gaps if g["gap_secs"] is not None]
    if measured:
        print(f"\n{'CALLER SIDE: last caller audio to first bot audio':<60} {'p50 ms':>8} {'p95 ms':>8} {'n':>4}")
        for name, vals in [("all turns", measured), ("turns with a tool call", [g for g in measured if g["tools"]]),
                           ("turns without", [g for g in measured if not g["tools"]])]:
            secs = [g["gap_secs"] for g in vals]
            if secs:
                print(f"{name:<60} {percentile(secs, 50) * 1000:>8.0f} {percentile(secs, 95) * 1000:>8.0f} "
                      f"{len(secs):>4}")
        filled = [g for g in measured if g.get("filler")]
        if filled:
            answers = [g["answer_text_secs"] for g in filled if g.get("answer_text_secs") is not None]
            print(f"{'turns with a filler: first audio (the filler)':<60} "
                  f"{percentile([g['gap_secs'] for g in filled], 50) * 1000:>8.0f} "
                  f"{percentile([g['gap_secs'] for g in filled], 95) * 1000:>8.0f} {len(filled):>4}")
            if answers:
                print(f"{'turns with a filler: answer text ready (before its TTS)':<60} "
                      f"{percentile(answers, 50) * 1000:>8.0f} {percentile(answers, 95) * 1000:>8.0f} {len(answers):>4}")
        print(f"over 1.5 s: {sum(g['gap_secs'] > 1.5 for g in measured)}/{len(measured)}; "
              f"no bot audio after the line: {len(gaps) - len(measured)}")
    print(f"\ncut-ins (user spoke < 1 s after the bot started): {len(cut_ins)} in {len(turns)} turns "
          f"({100 * len(cut_ins) / len(turns):.0f}%)")
    if greetings:
        g = [r["total_secs"] for r in greetings]
        print(f"\ngreeting (connect to first audio): p50 {percentile(g, 50) * 1000:.0f} ms, n={len(g)}")


if __name__ == "__main__":
    main()
