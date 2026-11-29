"""Message-history bounding: within one agent turn loop, and across a session.

Two problems, one module:

1. **Inside a ReAct loop** the history only grows (each turn appends the
   assistant message + its tool results) and every turn re-reads all of it.
   :func:`_compact_history` shrinks the *content* of older turns in place —
   clipping long text and tool-result bodies, keeping ``tool_use``/``tool_call``
   blocks so pairing and prompt caching stay valid — while the head (task/setup)
   and the most recent turns stay full. Batch-triggered every
   ``YGG_HISTORY_COMPACT_EVERY`` turns so the cache prefix is only invalidated
   occasionally.

2. **Across a session** the conversation grows for weeks.
   :class:`HistoryCompactor` implementations bound it between inputs:
   :class:`ClipCompactor` (no LLM; clips and drops the oldest turns) and
   :class:`SummaryCompactor` (folds the oldest turns into an LLM-written summary).

All knobs are read from the environment at *use* time, so a long-lived process
can be retuned without a restart.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from yggdrasil_lm.defaults import summary_model

if TYPE_CHECKING:
    from yggdrasil_lm.backends.llm import LLMBackend

# Defaults (env overrides are read on every call — see _knob).
_HISTORY_COMPACT_EVERY = 6
_HISTORY_HEAD_KEEP = 2
_HISTORY_RECENT_KEEP = 6
_HISTORY_ELIDE_CHARS = 600
_HISTORY_ELIDE_MARK = "…[history-elided]"

_CHARS_PER_TOKEN = 4          # rough, provider-agnostic estimate
SUMMARY_HEADER = "[Conversation summary so far]"
_SUMMARY_ACK = "Understood — I have the earlier conversation in mind."
_DROPPED_MARK = "[{n} earlier messages dropped]"


def _knob(env: str, default: int) -> int:
    raw = os.environ.get(env)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def compact_every() -> int:
    """Turn interval for in-loop compaction; 0 disables it."""
    return _knob("YGG_HISTORY_COMPACT_EVERY", _HISTORY_COMPACT_EVERY)


def _elide_chars() -> int:
    return _knob("YGG_HISTORY_ELIDE_CHARS", _HISTORY_ELIDE_CHARS)


# ---------------------------------------------------------------------------
# In-loop compaction (moved verbatim in behaviour from core/executor.py)
# ---------------------------------------------------------------------------

def _clip_for_history(text: str) -> str:
    """Clip an old message's text to a small head, marked so re-compaction is a no-op."""
    limit = _elide_chars()
    if len(text) <= limit or _HISTORY_ELIDE_MARK in text:
        return text
    return text[:limit] + f" {_HISTORY_ELIDE_MARK} (+{len(text) - limit} chars)"


def _shrink_tool_result_content(block: dict[str, Any]) -> None:
    """Clip a tool_result block's inner content in place (string or block list)."""
    inner = block.get("content")
    if isinstance(inner, str):
        block["content"] = _clip_for_history(inner)
    elif isinstance(inner, list):
        for ib in inner:
            if isinstance(ib, dict) and isinstance(ib.get("text"), str):
                ib["text"] = _clip_for_history(ib["text"])


def _shrink_message_content(msg: dict[str, Any]) -> None:
    """Shrink one old message's bulky content IN PLACE, preserving tool_use/tool_call
    blocks (pairing) and roles. Handles both Anthropic (content = str | list of blocks
    incl. tool_use/tool_result) and OpenAI (content = str, plus a tool_calls key) shapes."""
    content = msg.get("content")
    if isinstance(content, str):
        msg["content"] = _clip_for_history(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "text" and isinstance(block.get("text"), str):
                block["text"] = _clip_for_history(block["text"])
            elif bt == "tool_result":
                _shrink_tool_result_content(block)
            # tool_use / other blocks are left intact (needed for tool pairing).


def _compact_history(messages: list[dict[str, Any]]) -> None:
    """Shrink the MIDDLE of a long message history in place — everything except the
    head (task/setup) and the most recent turns. No messages are removed (tool pairing
    stays valid); only bulky old content is clipped. Idempotent (marked clips are
    skipped), so re-running only touches newly-aged messages."""
    head = _knob("YGG_HISTORY_HEAD_KEEP", _HISTORY_HEAD_KEEP)
    recent = _knob("YGG_HISTORY_RECENT_KEEP", _HISTORY_RECENT_KEEP)
    n = len(messages)
    if n <= head + recent:
        return
    for msg in messages[head : n - recent]:
        if isinstance(msg, dict):
            _shrink_message_content(msg)


# ---------------------------------------------------------------------------
# Cross-turn (session) compaction
# ---------------------------------------------------------------------------

def message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return json.dumps(content, default=str)


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(len(message_text(m)) for m in messages) // _CHARS_PER_TOKEN


def _recent_start(messages: list[dict[str, Any]], keep_recent: int) -> int:
    """Index where the kept tail begins — moved back to a user turn so roles alternate."""
    start = max(len(messages) - keep_recent, 0)
    while start > 0 and messages[start].get("role") != "user":
        start -= 1
    return start


class HistoryCompactor(Protocol):
    """Bounds a session's conversation history between inputs."""

    async def compact(
        self, messages: list[dict[str, Any]], *, backend: LLMBackend | None,
    ) -> list[dict[str, Any]]:
        """Return the (possibly shorter) history; must keep user/assistant alternation."""
        ...


@dataclass(frozen=True)
class ClipCompactor:
    """No-LLM compaction: clip old message bodies, drop the oldest beyond a cap."""

    max_messages: int = 200
    keep_recent: int = _HISTORY_RECENT_KEEP

    async def compact(
        self, messages: list[dict[str, Any]], *, backend: LLMBackend | None = None,
    ) -> list[dict[str, Any]]:
        out = list(messages)
        if len(out) > self.max_messages:
            start = _recent_start(out, self.max_messages - 2)
            dropped = start
            out = [
                {"role": "user", "content": _DROPPED_MARK.format(n=dropped)},
                {"role": "assistant", "content": _SUMMARY_ACK},
                *out[start:],
            ]
        for msg in out[: max(len(out) - self.keep_recent, 0)]:
            _shrink_message_content(msg)
        return out


@dataclass(frozen=True)
class SummaryCompactor:
    """Fold the oldest turns into one LLM-written summary when over a token budget.

    The summary call goes through the executor's backend, so it is recorded by
    ``RecordingBackend`` / replayed by ``StubBackend`` like any other call.
    """

    model: str = field(default_factory=summary_model)
    max_tokens: int = 4000
    keep_recent: int = _HISTORY_RECENT_KEEP
    summary_max_tokens: int = 1024
    instructions: str = (
        "Summarise the conversation below for your own future reference. Keep "
        "decisions, facts about the user, open questions and commitments. Be concise."
    )

    async def compact(
        self, messages: list[dict[str, Any]], *, backend: LLMBackend | None,
    ) -> list[dict[str, Any]]:
        if backend is None or estimate_tokens(messages) <= self.max_tokens:
            return list(messages)
        start = _recent_start(messages, self.keep_recent)
        if start == 0:
            return list(messages)
        transcript = "\n".join(
            f"{m.get('role', '?')}: {message_text(m)}" for m in messages[:start]
        )
        response = await backend.chat(
            self.model, self.instructions,
            [{"role": "user", "content": transcript}], [],
            max_tokens=self.summary_max_tokens,
        )
        summary = (response.text or response.reasoning).strip()
        return [
            {"role": "user", "content": f"{SUMMARY_HEADER}\n{summary}"},
            {"role": "assistant", "content": _SUMMARY_ACK},
            *messages[start:],
        ]
