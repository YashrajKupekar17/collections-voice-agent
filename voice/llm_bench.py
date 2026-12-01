"""Time to first token for candidate models, on the agent's real prompt, tools and call moments.

Streams like the voice pipeline does and times the first spoken word or the first tool-call fragment,
whichever comes first. Models take turns within each round so a slow minute on the network hits all of them.
This measures speed only; whether a faster model may talk to borrowers is decided by the eval suite.

Run:  uv run python -m voice.llm_bench gpt-4.1-mini-2025-04-14 gpt-5.4-mini gpt-5.4-nano --rounds 15
"""

import argparse
import json
import statistics
import time

from dotenv import load_dotenv
from openai import BadRequestError, OpenAI

from evals.runner import TODAY
from voice.bot import AGENT, demo_account

OPENING = "Hello, this is an AI assistant calling from YK Finance. This call is recorded. Am I speaking with Rahul Sharma?"
ACCOUNT = {"verified": True, "account": {"loan_number": "YK2W118842", "currency": "INR", "emi": 4500, "overdue": 5000,
           "overdue_breakdown": "November EMI 4500 (due 22 Nov, auto-debit returned unpaid) + bounce charge 500",
           "dpd": 3, "min_partial": 4500},
           "next": "Tell the borrower the overdue amount and ask when they can pay. The latest date a promise can be "
                   "for is 2026-12-02."}


def moments(system):
    """Three points in a call: a plain reply, a turn that should call a tool, and the reply after a tool result."""
    start = [{"role": "system", "content": system}, {"role": "assistant", "content": OPENING}]
    ask = start + [{"role": "user", "content": "Yes, this is Rahul."},
                   {"role": "assistant", "content": "Thank you, Rahul. Please tell me your date of birth and your PIN code."}]
    call = {"id": "call_1", "type": "function",
            "function": {"name": "verify_identity", "arguments": json.dumps(
                {"dob": "1992-05-05", "postal_code": "411014", "speaking_with_borrower": True})}}
    return {
        "reply": start + [{"role": "user", "content": "Yes, this is Rahul."}],
        "tool call": ask + [{"role": "user", "content": "Fifth May nineteen ninety two, PIN four one one zero one four."}],
        "after tool": ask + [{"role": "user", "content": "Fifth May nineteen ninety two, PIN four one one zero one four."},
                             {"role": "assistant", "content": None, "tool_calls": [call]},
                             {"role": "tool", "tool_call_id": "call_1", "content": json.dumps(ACCOUNT)}],
    }


def first_token(client, model, messages, extra):
    """Seconds to the first content or tool-call delta, and what came first."""
    started = time.perf_counter()
    stream = client.chat.completions.create(model=model, messages=messages, tools=AGENT.TOOLS, stream=True, **extra)
    for chunk in stream:
        delta = chunk.choices[0].delta if chunk.choices else None
        if delta and (delta.content or delta.tool_calls):
            elapsed = time.perf_counter() - started
            stream.close()
            return elapsed, "tool" if delta.tool_calls else "text"
    return time.perf_counter() - started, "empty"


def settings(client, model, messages):
    """Reasoning models run with reasoning off ("none"), or as low as the model allows ("minimal")."""
    if not model.startswith("gpt-5"):
        return {}
    for effort in ("none", "minimal", "low"):
        try:
            first_token(client, model, messages, {"reasoning_effort": effort})
            return {"reasoning_effort": effort}
        except BadRequestError:
            continue
    raise ValueError(f"{model}: no low reasoning effort accepted")


def p(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def main():
    load_dotenv(".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("models", nargs="+")
    parser.add_argument("--rounds", type=int, default=15)
    args = parser.parse_args()

    client = OpenAI(timeout=20, max_retries=0)
    calls = moments(AGENT.system_prompt(demo_account(), TODAY))
    extras = {m: settings(client, m, calls["reply"]) for m in args.models}
    times = {(m, name): [] for m in args.models for name in calls}
    kinds = {(m, name): [] for m in args.models for name in calls}
    for _ in range(args.rounds):
        for name, messages in calls.items():
            for model in args.models:
                secs, kind = first_token(client, model, messages, extras[model])
                times[model, name].append(secs)
                kinds[model, name].append(kind)

    print(f"{args.rounds} rounds; ms to first token (p50 / p95); what came first\n")
    for model in args.models:
        print(f"{model} {extras[model] or ''}")
        for name in calls:
            t = times[model, name]
            seen = {k: kinds[model, name].count(k) for k in set(kinds[model, name])}
            print(f"  {name:<11} {statistics.median(t) * 1000:>6.0f} / {p(t, 0.95) * 1000:>6.0f}   {seen}")


if __name__ == "__main__":
    main()
