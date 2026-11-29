"""Runnable local example: a long-lived conversation with memory.

``app.session(...)`` keeps the history, compacts it, checkpoints after every
input, and restores it all after a restart. ``session.remember`` stores a
long-term fact that only this session's agent ever sees.

Run:
    python -m examples.chat_session
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from yggdrasil_lm import ClipCompactor, GraphApp, SQLiteGraphStore
from yggdrasil_lm.backends.llm import LLMResponse
from yggdrasil_lm.testing import StubBackend, end_turn


def _reply(model: str, system: str, messages: list[dict[str, Any]], tools: Any) -> LLMResponse:
    knows_tea = "prefers tea" in system
    return end_turn(f"({len(messages)} msgs in context, knows tea={knows_tea}) ok")


async def run_demo(db_path: Path | None = None) -> list[str]:
    db = db_path or Path(tempfile.mkdtemp()) / "chat.db"

    app = GraphApp(store=SQLiteGraphStore(db), backend=StubBackend(_reply))
    agent = await app.add_agent("Assistant", system_prompt="You are a helpful assistant.")
    session = await app.session("user-42", agent, compactor=ClipCompactor(max_messages=50))
    await session.remember("The user prefers tea over coffee.")
    replies = [
        (await session.send(text)).outputs[agent.node_id]["text"]
        for text in ("Hi!", "What should I drink?")
    ]
    await session.close()
    await app.store.close()

    # Restart: the conversation and the memory come back from the store.
    app = GraphApp(store=SQLiteGraphStore(db), backend=StubBackend(_reply))
    session = await app.session("user-42", agent.node_id)
    ctx = await session.send("Remind me what we discussed.")
    replies.append(ctx.outputs[agent.node_id]["text"])
    print(f"history after restart: {len(session.history)} messages")
    for line in replies:
        print(line)
    await app.store.close()
    return replies


if __name__ == "__main__":
    asyncio.run(run_demo())
