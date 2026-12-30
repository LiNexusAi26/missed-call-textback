"""Decide how urgent a texted problem is and which service it needs.

Safety-critical detection is deterministic keyword matching: a model can add nuance
for routine requests, but it can never downgrade a gas smell to "routine".
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PROMPTS = _HERE / "prompts" if (_HERE / "prompts").is_dir() else _HERE.parents[1] / "prompts"

# Life-safety: tell them to get out and call 911 / the utility before anything else.
# Leans toward matching: a false alarm costs one page, a miss can cost a life.
_FEW = r"(?:(?!water\b)[\w']+\W+){0,3}?"  # up to three words in between, but not "gas water heater"
LIFE_SAFETY = re.compile(
    rf"\bsmell\w*\W+{_FEW}(?:gas|smoke|burning|rotten eggs?)\b"
    rf"|\bgas\W+{_FEW}(?:smell\w*|odou?r|leak\w*)\b"
    rf"|\bleak\w*\W+{_FEW}gas\b"
    r"|\b(?:furnace|heater|unit|outlet|panel|wires?|wiring|boiler|ac|it|it's) (?:is |are |was )?smoking\b"
    rf"|\bsee(?:ing)?\W+{_FEW}smoke\b"
    r"|\b(smell (of )?gas|gas (smell|leak|odor)|smells? like (gas|rotten eggs?)|rotten egg"
    r"|carbon monoxide|co (alarm|detector)|co2? (alarm|detector) (is )?(going off|beeping)"
    r"|on fire|caught fire|(there'?s|is) a fire|fire in the|smoke (is )?(coming|pouring)|smoke from"
    r"|sparks? (from|coming|flying)|sparking|burning (smell|plastic|wire)|electrical fire)", re.I)

# Urgent property/health risk: page the on-call tech now.
URGENT = re.compile(
    r"\b(emergency|urgent|asap|no heat|heat (is )?(out|not working|stopped)|furnace (is )?(out|dead|not working)"
    r"|(furnace|heater|heat pump|boiler|heat) (won'?t|wont|doesn'?t|isn'?t|is not|will not) (turn on|start|fire up|ignite|kick on|work|heat)"
    r"|no (ac|a/c|air|cooling)|(ac|a/c) (is )?(out|dead|not working)|freezing|frozen pipes?|burst pipe"
    r"|flood(ing|ed)?|water (everywhere|pouring|gushing)|leak(ing)? (through|from) (the )?ceiling"
    r"|sewage|backed up|no (hot )?water|elderly|baby|infant|newborn|oxygen|medical)", re.I)

SERVICE_RULES = [
    ("install_estimate", re.compile(r"\b(new (system|unit|ac|furnace|heat pump)|replace(ment)?|quote|estimate|install)", re.I)),
    ("tuneup", re.compile(r"\b(tune[- ]?up|maintenance|service (check|plan)|annual|inspection|clean(ing)?)\b", re.I)),
]


@dataclass
class Triage:
    level: str        # "life_safety" | "urgent" | "routine"
    service_id: str   # receptionist-mcp service id
    reason: str


def triage(text: str) -> Triage:
    if m := LIFE_SAFETY.search(text):
        return Triage("life_safety", "diagnostic", m.group(0))
    if m := URGENT.search(text):
        return Triage("urgent", "diagnostic", m.group(0))
    for service_id, pattern in SERVICE_RULES:
        if pattern.search(text):
            return Triage("routine", service_id, "keyword")
    return Triage("routine", "diagnostic", "default")


def triage_with_claude(text: str, api_key: str | None = None, model: str = "claude-haiku-5-5") -> Triage:
    """Rules first; Claude only refines *routine* requests (service type), never safety."""
    base = triage(text)
    key = api_key or os.getenv("ANTHROPIC_API_KEY")
    if base.level != "routine" or base.reason != "default" or not key:
        return base
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({"model": model, "max_tokens": 60,
                         "system": (PROMPTS / "classify-service-request.md").read_text(),
                         "messages": [{"role": "user", "content": text}]}).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            out = json.loads(json.loads(resp.read())["content"][0]["text"])
    except Exception:  # noqa: BLE001 - fall back to rules on any API/parse failure
        return base
    level = "urgent" if out.get("urgent") is True else "routine"  # model may upgrade, never downgrade
    service = out.get("service_id") if out.get("service_id") in ("diagnostic", "tuneup", "install_estimate") else "diagnostic"
    return Triage(level, service, "claude")
