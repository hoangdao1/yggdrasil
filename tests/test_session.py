"""Phase 4 of the always-on plan: Session API, history compaction, graph memory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from yggdrasil_lm.app import GraphApp
from yggdrasil_lm.backends.llm import LLMResponse
from yggdrasil_lm.backends.sqlite import SQLiteGraphStore
from yggdrasil_lm.core.history import (
    SUMMARY_HEADER,
    ClipCompactor,
    SummaryCompactor,
    estimate_tokens,
)
from yggdrasil_lm.core.nodes import ApprovalNode
from yggdrasil_lm.runtime import Session, SessionPausedError
from yggdrasil_lm.testing import StubBackend, end_turn, tool_use
from yggdrasil_lm.tools.memory import remember

LONG_SESSION_TURNS = 200
TOKEN_BUDGET = 500


def _echo_backend() -> StubBackend:
    """Replies 'reply to <last user text>' and reports how much history it saw."""
    def respond(model: str, system: str, messages: list[dict[str, Any]], tools: Any) -> LLMResponse:
        if "Summarise the conversation" in system:
            return end_turn("the user asked many things")
        last = messages[-1]["content"]
        return end_turn(f"reply to {last} (saw {len(messages)} messages)")
    return StubBackend(respond)


async def test_send_records_history_and_restores_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    app = GraphApp(store=SQLiteGraphStore(db), backend=_echo_backend())
    agent = await app.add_agent("Bot")
    session = await app.session("user-42", agent)
    ctx = await session.send("hello")
    assert "reply to hello" in ctx.outputs[agent.node_id]["text"]
    await session.send("again")
    assert [m["role"] for m in session.history] == ["user", "assistant"] * 2
    await session.close()
    await app.store.close()

    app2 = GraphApp(store=SQLiteGraphStore(db), backend=_echo_backend())
    resumed = await app2.session("user-42", agent.node_id)
    assert len(resumed.history) == 4  # noqa: PLR2004
    ctx = await resumed.send("third")
    # The agent saw the 4 restored history messages (+ state + the new query).
    assert "saw" in ctx.outputs[agent.node_id]["text"]
    assert len(resumed.history) == 6  # noqa: PLR2004
    checkpoints = await app2.store.list_checkpoints("user-42")
    assert len(checkpoints) <= 3  # noqa: PLR2004 — pruned to keep_checkpoints
    await app2.store.close()


async def test_long_session_stays_under_budget_with_summary_compactor() -> None:
    app = GraphApp(backend=_echo_backend())
    agent = await app.add_agent("Bot")
    compactor = SummaryCompactor(max_tokens=TOKEN_BUDGET, keep_recent=4)
    session = await app.session("long", agent, compactor=compactor, checkpoint=False)
    for i in range(LONG_SESSION_TURNS):
        await session.send(f"question number {i} " + "x" * 40)
    assert estimate_tokens(session.history) <= TOKEN_BUDGET * 2
    assert session.history[0]["content"].startswith(SUMMARY_HEADER)
    assert session.history[0]["role"] == "user"
    assert all(a["role"] != b["role"] for a, b in zip(session.history, session.history[1:]))


async def test_clip_compactor_caps_message_count() -> None:
    history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " + "y" * 2000}
        for i in range(50)
    ]
    out = await ClipCompactor(max_messages=10, keep_recent=2).compact(history)
    assert len(out) <= 10  # noqa: PLR2004
    assert out[0]["role"] == "user" and "dropped" in out[0]["content"]
    assert len(out[2]["content"]) < 2000  # noqa: PLR2004 — old body clipped
    assert out[-1]["content"] == history[-1]["content"]    # recent kept whole


async def test_summary_compactor_is_noop_under_budget_or_without_backend() -> None:
    short = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    assert await SummaryCompactor().compact(short, backend=_echo_backend()) == short
    big = short * 2000
    assert await SummaryCompactor(max_tokens=1).compact(big, backend=None) == big


async def test_paused_session_refuses_input_until_resumed() -> None:
    app = GraphApp(backend=_echo_backend())
    gate = await app.add_agent("Gate", pause_before=True, wait_for_input="ok?")
    session = await app.session("p", gate, checkpoint=False)
    await session.send("start")
    assert session.is_paused and session.pending_pause is not None
    with pytest.raises(SessionPausedError, match="paused"):
        await session.send("more")
    ctx = await session.resume()
    assert not session.is_paused
    assert "reply to start" in ctx.outputs[gate.node_id]["text"]
    assert session.history[-1]["role"] == "assistant"
    with pytest.raises(ValueError, match="not paused"):
        await session.resume()


async def test_approve_decides_the_inbox_task() -> None:
    app = GraphApp(backend=_echo_backend())
    done = await app.add_agent("Done")
    approval = ApprovalNode(name="Manager", approved_target_id=done.node_id)
    await app.store.upsert_node(approval)
    session = await app.session("a", approval.node_id, checkpoint=False)
    await session.send("please approve")
    (task_id,) = session.ctx.state.inbox
    ctx = await session.approve(task_id, approver="mgr-1")
    assert ctx.state.inbox[task_id].status == "approved"
    assert done.node_id in ctx.outputs
    with pytest.raises(KeyError):
        await session.approve(task_id)


async def test_memories_are_scoped_to_their_session() -> None:
    app = GraphApp(backend=StubBackend([end_turn("ok")]))
    agent = await app.add_agent("Bot")
    alice = await app.session("alice", agent, checkpoint=False)
    bob = await app.session("bob", agent, checkpoint=False)
    await alice.remember("Alice prefers email")
    assert await alice.memories() == ["Alice prefers email"]
    assert await bob.memories() == []

    backend = app.executor._backend
    assert isinstance(backend, StubBackend)
    await bob.send("hi")
    await alice.send("hi")
    bob_system, alice_system = backend.calls[-2][1], backend.calls[-1][1]
    assert "Alice prefers email" in alice_system
    assert "Alice prefers email" not in bob_system


async def test_agent_can_remember_through_the_tool() -> None:
    backend = StubBackend([
        tool_use("t1", "remember", {"fact": "likes tea"}),
        end_turn("noted"),
    ])
    app = GraphApp(backend=backend)
    app.use_default_tools()
    agent = await app.add_agent("Bot")
    tool = await app.add_tool(
        "remember", callable_ref="tools.memory.remember",
        description="Remember a fact", input_schema={"type": "object"},
    )
    await app.connect_tool(agent, tool)
    session = await app.session("t", agent, checkpoint=False)
    await session.send("I like tea")
    assert await session.memories() == ["likes tea"]
    assert (await remember({}, store=app.store, session_id="t")) == {"error": "fact required"}


async def test_closed_session_rejects_use() -> None:
    app = GraphApp(backend=StubBackend([end_turn("ok")]))
    agent = await app.add_agent("Bot")
    session = await Session.open(app.executor, "c", agent.node_id)
    await session.close()
    await session.close()
    with pytest.raises(RuntimeError, match="closed"):
        await session.send("x")
