"""Post-call extraction: after the call, an LLM reads the transcript and proposes facts with the borrower's
own words as the quote. Code then keeps only what checks out (memory/facts.py).

After the call, not during it (D-021): no tool call mid-turn, corrections inside the call resolve on the full
transcript, and it is what Retell ("post-call extraction") and ElevenLabs ("data collection") do.
It runs as an outbox job queued with the call's end, so a crash retries it, and its writes commit with the job.
"""

import json

from loguru import logger

from memory.facts import FIELDS, keep, save_facts

MODEL = "gpt-4.1-mini-2025-04-14"

def describe(name, spec):
    """One line of the extractor's instruction, from the field config."""
    line = f"- {name}: {spec['describe']}"
    if spec["type"] == "day":
        return line + ". Value: the day as a number 1-31."
    if spec["type"] == "time_range":
        return line + '. Value: "HH:MM-HH:MM" in 24-hour time, within 08:00-19:00.'
    options = "; ".join(f'"{code}" ({c["describe"]})' for code, c in spec["choices"].items())
    return line + f". Value: one of {options}."


def instruction(fields=FIELDS):
    return ("You read a phone call between a lender's agent and a borrower. List only these facts, and only if "
            "the borrower themselves stated them:\n" + "\n".join(describe(n, s) for n, s in fields.items()) +
            "\n\nFor each fact give the quote: the borrower's exact words that state it, copied from one of their "
            "turns. If they changed their answer, give the last one. Don't list anything the agent suggested that "
            "the borrower didn't state. Don't list anything else. An empty list is a good answer.")


def schema(fields=FIELDS):
    """OpenAI structured output: the reply always parses, and field names are limited to the config."""
    fact = {"type": "object", "additionalProperties": False, "required": ["field", "value", "quote"],
            "properties": {"field": {"type": "string", "enum": list(fields)},
                           "value": {"type": "string"}, "quote": {"type": "string"}}}
    return {"name": "facts", "strict": True,
            "schema": {"type": "object", "additionalProperties": False, "required": ["facts"],
                       "properties": {"facts": {"type": "array", "items": fact}}}}


def transcript_text(turns):
    return "\n".join(f"{t['speaker'].upper()}: {t['text']}" for t in turns)


def propose(client, turns):
    """The LLM's proposed facts (unchecked)."""
    resp = client.chat.completions.create(
        model=MODEL, temperature=0,
        messages=[{"role": "system", "content": instruction()}, {"role": "user", "content": transcript_text(turns)}],
        response_format={"type": "json_schema", "json_schema": schema()},
    )
    return json.loads(resp.choices[0].message.content)["facts"]


def borrower_turns(turns):
    return [t["text"] for t in turns if t["speaker"] == "borrower"]


def extract_memory(proposer):
    """Outbox handler for 'extract_memory' jobs. proposer(turns) -> proposed facts (the LLM, or a fake in tests)."""

    def handle(conn, payload):
        attempt_id = payload["attempt_id"]
        borrower_id, verified, transcript, ended_at = conn.execute(
            "SELECT borrower_id, verified, transcript, ended_at FROM attempt WHERE id = %s",
            (attempt_id,)).fetchone()
        if not verified or not transcript:  # queued only for verified calls; checked again here
            return
        kept, rejected = keep(proposer(transcript), borrower_turns(transcript))
        save_facts(conn, borrower_id, attempt_id, kept, ended_at)
        logger.info(f"attempt {attempt_id}: kept {sorted(kept)}, rejected {[(r['field'], r['why']) for r in rejected]}")

    return handle
