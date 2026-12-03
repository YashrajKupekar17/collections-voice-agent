"""Releases: what handled a call, pinned as one ID, and which release a call gets (stable or canary).

  uv run python -m ops.release            the releases configured in ops/releases.yaml, with their manifests

The release ID is a hash of everything that changes the agent's behaviour, not only the code: the agent's
prompt (rendered for a fixed reference account) and tools, the model snapshot, the compliance rules, the policy
corpus, the memory fields, the reply-check and audit prompts and models, and the code commit. Change any of
them and the ID changes, so a complaint months later can be checked against exactly what ran.
"""

import hashlib
import importlib
import json
import subprocess
from datetime import date
from pathlib import Path

import yaml

CONFIG = Path(__file__).parent / "releases.yaml"
REFERENCE_ACCOUNT = {"borrower": "Reference Borrower", "jurisdiction": "IN"}  # renders the prompt template


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:12]


def code_commit():
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", "*.py", "*.yaml"],
                               capture_output=True, text=True).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


class Release:
    """An agent with its model, exposing what the bot and the eval runner read from an agent module."""

    def __init__(self, name, agent, model):
        module = importlib.import_module(f"agent.{agent}")
        self.name, self.agent = name, agent
        self.VERSION, self.TOOLS, self.ENFORCE = module.VERSION, module.TOOLS, module.ENFORCE
        self.system_prompt = module.system_prompt
        self.MODEL = model
        self.MODEL_OPTIONS = {"reasoning_effort": "none"} if model.startswith("gpt-5") else {}
        self.manifest = manifest(self)
        self.id = digest(self.manifest)


def manifest(release):
    from compliance import audit, review
    from compliance.rules import RULES_VERSION
    from memory.facts import CONFIG as FIELDS
    from policy.search import corpus_version

    prompt = release.system_prompt(REFERENCE_ACCOUNT, f"{date(2026, 1, 1)} (Thursday)")
    return {"agent": release.VERSION, "prompt": digest(prompt), "tools": digest(release.TOOLS),
            "model": release.MODEL, "rules": RULES_VERSION, "corpus": corpus_version(),
            "memory_fields": digest(Path(FIELDS).read_text()),
            "review": digest([review.MODEL, review.INSTRUCTION, review.RULES, review.EXAMPLES, review.FACT_IDS]),
            "audit": digest([audit.MODEL, audit.INSTRUCTION, audit.RULES]), "code": code_commit()}


def load(path=CONFIG):
    """(stable, canary or None, canary_percent) from the config."""
    config = yaml.safe_load(Path(path).read_text())
    stable = Release("stable", **config["stable"])
    canary = Release("canary", **config["canary"]) if config.get("canary") else None
    if canary and canary.ENFORCE != stable.ENFORCE:  # the call's pipeline is built the same way for both
        raise ValueError("stable and canary must both enforce the guardrails, or neither")
    percent = int(config.get("canary_percent") or 0) if canary else 0
    if not 0 <= percent <= 100:
        raise ValueError(f"canary_percent must be 0-100, got {percent}")
    return stable, canary, percent


def bucket(case_id):
    """0-99, the same every time for a case: a borrower stays with one release across calls."""
    return int(hashlib.sha256(f"case-{case_id}".encode()).hexdigest(), 16) % 100


def choose(case_id, stable, canary, percent):
    if canary is None or case_id is None or percent <= 0:
        return stable
    return canary if bucket(case_id) < percent else stable


def main():
    stable, canary, percent = load()
    for release in [stable, canary]:
        if release:
            print(f"{release.name}: {release.id}  {json.dumps(release.manifest)}")
    print(f"canary share: {percent}%")


if __name__ == "__main__":
    main()


_cache = {"mtime": None, "value": None}


def current(path=CONFIG):
    """load(), re-read only when the file changes: a rollback (canary_percent: 0) applies from the next call,
    without a restart."""
    mtime = Path(path).stat().st_mtime
    if _cache["mtime"] != mtime:
        _cache["value"], _cache["mtime"] = load(path), mtime
    return _cache["value"]
