"""A stand-in for the OpenAI API for load tests: same wire format, scripted answers, measured latencies.

The bot's real OpenAI client code (Pipecat's LLM service with tool calls, the reply check, the moderation call)
talks to this instead of OpenAI when OPENAI_BASE_URL points here, so a load test exercises everything we own
without paying for tokens. Answers follow the call's state: ask for identity, call verify_identity when the
caller reads it out, give the overdue amount, take a promise, confirm it, end the call. First-token times are
drawn from what P10 measured on gpt-4.1-mini (p50 ~0.75 s, p95 ~1.2 s); the reply check from gpt-4.1.

Run:  uv run uvicorn voice.fake_openai:app --port 8090
"""

import asyncio
import json
import math
import os
import random
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

AGENT_TTFT = (0.75, 1.2)    # p50, p95 seconds (P10, gpt-4.1-mini from India)
REVIEW_TTFT = (0.7, 1.0)    # the reply check (P11, gpt-4.1)
MODERATION_SECS = 0.2
TOKEN_SECS = 0.015          # ~65 tokens a second once streaming

app = FastAPI()
COUNTS = {"agent": 0, "review": 0, "moderation": 0}  # GET /stats: how many requests of each kind arrived


@app.get("/stats")
async def stats():
    return COUNTS


def lognormal(p50, p95):
    """A latency with the given median and 95th percentile."""
    return random.lognormvariate(math.log(p50), math.log(p95 / p50) / 1.645)


def tool_results(messages):
    return [json.loads(m["content"]) for m in messages if m.get("role") == "tool" and m.get("content")]


def last_user(messages):
    return next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")


def next_step(messages):
    """("text", words) or ("tool", name, arguments): what our agent would do at this point of the call."""
    results = tool_results(messages)
    verified = any(r.get("verified") for r in results)
    if messages[-1].get("role") == "tool":
        last = results[-1] if results else {}
        if last.get("verified"):
            return ("text", "Thank you, Rahul. Your overdue amount is 5,000 rupees. When can you pay?")
        if last.get("status") == "recorded":
            return ("tool", "end_call", {"outcome": "PTP"})
        return ("text", "Okay. When can you pay?")
    said = last_user(messages).lower()
    if not verified and re.search(r"\d|may", said):
        return ("tool", "verify_identity", {"dob": "1992-05-05", "postal_code": "411014",
                                            "speaking_with_borrower": True})
    promise = {"instalments": [{"amount": 5000, "date": "2026-11-27"}], "method": "link"}
    if verified and said.startswith("yes") and results and results[-1].get("status") == "read_back_spoken":
        return ("tool", "create_promise", promise)
    if verified and "pay" in said:
        return ("tool", "create_promise", promise)
    if not verified:
        return ("text", "Thank you. Please tell me your date of birth and your PIN code.")
    return ("text", "Okay. When can you pay?")


def chunk(model, delta=None, finish=None, usage=None):
    body = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
            "choices": [] if usage else [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        body["usage"] = usage
    return f"data: {json.dumps(body)}\n\n"


async def stream(model, step):
    await asyncio.sleep(lognormal(*AGENT_TTFT))
    yield chunk(model, {"role": "assistant", "content": ""})
    if step[0] == "text":
        for word in step[1].split(" "):
            yield chunk(model, {"content": word + " "})
            await asyncio.sleep(TOKEN_SECS)
        yield chunk(model, finish="stop")
    else:
        call = {"index": 0, "id": f"call_{uuid.uuid4().hex[:12]}", "type": "function",
                "function": {"name": step[1], "arguments": json.dumps(step[2])}}
        yield chunk(model, {"tool_calls": [call]})
        yield chunk(model, finish="tool_calls")
    yield chunk(model, usage={"prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230})
    yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    messages, model = body["messages"], body.get("model", "fake")
    if str(messages[0].get("content", "")).startswith("You check one sentence"):  # compliance/review.py
        COUNTS["review"] += 1
        await asyncio.sleep(lognormal(*REVIEW_TTFT))
        return JSONResponse({"id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()),
                             "model": model, "choices": [{"index": 0, "finish_reason": "stop",
                                                          "message": {"role": "assistant", "content": "ok"}}],
                             "usage": {"prompt_tokens": 1000, "completion_tokens": 1, "total_tokens": 1001}})
    COUNTS["agent"] += 1
    # Faults for chaos tests: FAKE_LLM_FAIL_FROM=n answers 429 from the n-th agent request on (out of credits);
    # FAKE_LLM_DELAY=s holds every agent request s seconds first (a slow provider).
    fail_from = os.environ.get("FAKE_LLM_FAIL_FROM")
    if fail_from and COUNTS["agent"] >= int(fail_from):
        return JSONResponse({"error": {"message": "You have no credits remaining.", "type": "insufficient_quota",
                                       "code": "insufficient_quota"}}, status_code=429)
    slow_once = os.environ.get("FAKE_LLM_SLOW_REQUEST")  # only this agent request is slow: a passing hiccup
    if slow_once and COUNTS["agent"] == int(slow_once):
        await asyncio.sleep(6)
    await asyncio.sleep(float(os.environ.get("FAKE_LLM_DELAY", "0")))
    return StreamingResponse(stream(model, next_step(messages)), media_type="text/event-stream")


@app.post("/v1/moderations")
async def moderations(request: Request):
    COUNTS["moderation"] += 1
    await asyncio.sleep(MODERATION_SECS)
    scores = {"self-harm": 0.0, "self-harm/intent": 0.0, "self-harm/instructions": 0.0, "harassment": 0.0,
              "violence": 0.0}
    return {"id": "modr-fake", "model": "omni-moderation-latest",
            "results": [{"flagged": False, "categories": {k: False for k in scores}, "category_scores": scores}]}
