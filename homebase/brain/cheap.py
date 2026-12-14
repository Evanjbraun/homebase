"""Model defaults: deterministic code first, Haiku for the rest.

Anything Homebase can do reliably with plain code (fetching from known APIs, windows,
dedupe, health, rules for item kinds whose meaning is certain) never reaches a model.
What's left (reading unfamiliar MCP tools, judging priority, summarizing) defaults to a
small model at medium effort. The model only gathers, sorts, and summarizes; doing the
work (replies, reviews) is for the user and their own agents. A model or effort set in
config.toml or on the Jobs page wins.
"""

from __future__ import annotations

CHEAP_MODEL = {"claude_cli": "claude-haiku-5-5"}  # codex: its own default model
CHEAP_EFFORT = "medium"
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def default_model(kind: str, provider: str) -> str | None:
    return CHEAP_MODEL.get(provider)


def default_effort(kind: str) -> str | None:
    return CHEAP_EFFORT


def check_effort(value: object, where: str) -> str | None:
    """None, or a valid effort level; anything else is a config error."""
    if value is None or value == "":
        return None
    if value not in EFFORTS:
        raise ValueError(f"{where} effort must be one of {', '.join(EFFORTS)}")
    return str(value)
