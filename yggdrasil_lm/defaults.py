"""Model defaults, in one place.

Each is read when a node / executor is created (not at import), and can be
overridden per deployment with an environment variable — so a long-lived
process picks up a new default on its next construction, and upgrading a model
is a one-line change here rather than a hunt through the codebase.
"""

from __future__ import annotations

import os

_AGENT_MODEL = "claude-sonnet-4-6"
_ROUTER_MODEL = "claude-haiku-4-5-20251001"
_SUMMARY_MODEL = "claude-haiku-4-5-20251001"


def agent_model() -> str:
    """Default ``AgentNode.model`` (env: ``YGG_DEFAULT_AGENT_MODEL``)."""
    return os.environ.get("YGG_DEFAULT_AGENT_MODEL", _AGENT_MODEL)


def router_model() -> str:
    """Default model for LLM routing / intent inference (env: ``YGG_DEFAULT_ROUTER_MODEL``)."""
    return os.environ.get("YGG_DEFAULT_ROUTER_MODEL", _ROUTER_MODEL)


def summary_model() -> str:
    """Default model for ``SummaryCompactor`` (env: ``YGG_DEFAULT_SUMMARY_MODEL``)."""
    return os.environ.get("YGG_DEFAULT_SUMMARY_MODEL", _SUMMARY_MODEL)
