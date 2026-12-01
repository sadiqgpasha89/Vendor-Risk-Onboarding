"""Record the hash of prompts and model request code so changes are explicit in review: python -m tools.prompt_lock

Updating the lock does not approve anything: a changed hash is a new model release that needs its own live evaluation (docs/LLM_RELEASES.md).
"""
from __future__ import annotations

import json
from pathlib import Path

from vro.agents.prompts import PROMPT_VERSION
from vro.llm_release import prompt_hash

LOCK = Path(__file__).resolve().parent.parent / "evals" / "prompt_lock.json"


def current() -> dict:
    return {"prompt_version": PROMPT_VERSION, "prompt_hash": prompt_hash()}


if __name__ == "__main__":
    LOCK.write_text(json.dumps(current(), indent=1) + "\n")
    print(LOCK.read_text())
