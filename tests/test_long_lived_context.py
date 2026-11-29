"""Phase 1 of the always-on plan: contexts that live across many runs.

- the hop budget applies per run, not over the context's lifetime
- resuming a pause_before never mutates the shared graph
- resuming a pause_after continues past the node instead of re-running it
- async event hooks are tracked, logged on failure, and drainable
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from yggdrasil_lm.core.executor import ExecutionContext, GraphExecutor
from yggdrasil_lm.core.nodes import AgentNode, ApprovalNode
from yggdrasil_lm.core.store import NetworkXGraphStore
from yggdrasil_lm.testing import StubBackend, end_turn

RUNS_BEYOND_DEFAULT_BUDGET = 25
SMALL_BUDGET = 2


async def _single_agent(**agent_kwargs: Any) -> tuple[GraphExecutor, AgentNode]:
    store = NetworkXGraphStore()
    agent = AgentNode(name="Bot", **agent_kwargs)
    await store.upsert_node(agent)
    return GraphExecutor(store, backend=StubBackend([end_turn("ok")])), agent


# ---------------------------------------------------------------------------
# 1a — per-run hop budget
# ---------------------------------------------------------------------------

async def test_reused_context_is_not_starved_by_lifetime_hops() -> None:
    executor, agent = await _single_agent()
    ctx = ExecutionContext(query="")
    for i in range(RUNS_BEYOND_DEFAULT_BUDGET):
        ctx = await executor.run(agent.node_id, f"turn {i}", execution_context=ctx)
        assert ctx.outputs[agent.node_id]["text"] == "ok"
    assert ctx.hop_count == RUNS_BEYOND_DEFAULT_BUDGET   # lifetime total kept
    assert ctx.run_hops == 1                             # budget is per run


async def test_resume_keeps_the_paused_runs_budget() -> None:
    store = NetworkXGraphStore()
    second = AgentNode(name="Second", pause_before=True)
    first = AgentNode(name="First", routing_table={"default": second.node_id})
    for node in (first, second):
        await store.upsert_node(node)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))

    # The pause_before gate did no work, so its hop is refunded: only First counts.
    ctx = await executor.run(first.node_id, "go", max_hops=SMALL_BUDGET)
    assert ctx.is_paused() and ctx.run_hops == 1
    # The resume continues the same run (no reset): First + Second = the whole budget.
    ctx = await executor.resume(second.node_id, ctx)
    assert ctx.run_hops == SMALL_BUDGET
    assert ctx.outputs[second.node_id]["text"] == "ok"

    # A resume that starts with the budget spent does not get a fresh one.
    ctx = await executor.run(first.node_id, "go", max_hops=SMALL_BUDGET)
    ctx.run_hops = SMALL_BUDGET
    ctx = await executor.resume(second.node_id, ctx)
    assert ctx.outputs[second.node_id].get("status") == "paused"   # Second never ran


def test_old_snapshot_without_run_hops_restores_budget_from_hop_count() -> None:
    snap = ExecutionContext(query="q", hop_count=7).snapshot()
    del snap["run_hops"]
    assert ExecutionContext.from_snapshot(snap).run_hops == 7  # noqa: PLR2004


# ---------------------------------------------------------------------------
# 1b — resume must not mutate the shared graph
# ---------------------------------------------------------------------------

async def test_resuming_one_session_leaves_other_sessions_pausing() -> None:
    executor, agent = await _single_agent(pause_before=True)

    ctx_a = await executor.run(agent.node_id, "a")
    ctx_b = await executor.run(agent.node_id, "b")
    assert ctx_a.is_paused() and ctx_b.is_paused()

    ctx_a = await executor.resume(agent.node_id, ctx_a)
    assert not ctx_a.is_paused()
    assert ctx_a.outputs[agent.node_id]["text"] == "ok"

    stored = await executor.store.get_node(agent.node_id)
    assert isinstance(stored, AgentNode) and stored.pause_before  # graph untouched
    assert ctx_b.is_paused()
    fresh = await executor.run(agent.node_id, "c")
    assert fresh.is_paused()


async def test_pause_before_is_consumed_once_per_resume() -> None:
    executor, agent = await _single_agent(pause_before=True)
    ctx = await executor.run(agent.node_id, "a")
    ctx = await executor.resume(agent.node_id, ctx)
    assert not ctx.is_paused()
    # A later run on the same context reaches the gate again and pauses.
    ctx = await executor.run(agent.node_id, "again", execution_context=ctx)
    assert ctx.is_paused()


async def test_approval_wait_does_not_spend_the_hop_budget() -> None:
    store = NetworkXGraphStore()
    done = AgentNode(name="Done")
    approval = ApprovalNode(name="Manager", approved_target_id=done.node_id)
    for node in (done, approval):
        await store.upsert_node(node)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("shipped")]))
    ctx = await executor.run(approval.node_id, "refund", max_hops=SMALL_BUDGET)
    assert ctx.is_paused() and ctx.run_hops == 0
    ctx.state.data["approval"] = {"approved": True}
    ctx = await executor.resume(approval.node_id, ctx)
    assert ctx.run_hops == SMALL_BUDGET                         # approval + Done, nothing more
    assert ctx.outputs[done.node_id]["text"] == "shipped"


async def _pause_after_graph() -> tuple[GraphExecutor, StubBackend, AgentNode, AgentNode]:
    store = NetworkXGraphStore()
    finisher = AgentNode(name="Finisher")
    drafter = AgentNode(name="Drafter", pause_after=True, routing_table={"default": finisher.node_id})
    for node in (finisher, drafter):
        await store.upsert_node(node)
    backend = StubBackend([end_turn("draft"), end_turn("final")])
    return GraphExecutor(store, backend=backend), backend, drafter, finisher


async def test_resuming_pause_after_continues_past_the_node() -> None:
    executor, backend, drafter, finisher = await _pause_after_graph()
    ctx = await executor.run(drafter.node_id, "write")
    assert ctx.is_paused() and ctx.state.pending_pause.reason == "pause_after"
    assert ctx.run_hops == 1                                    # the drafter did its work

    ctx = await executor.resume(drafter.node_id, ctx)            # re-enter at the paused node
    assert not ctx.is_paused()
    assert ctx.outputs[drafter.node_id]["text"] == "draft"      # earlier result, not re-run
    assert ctx.outputs[finisher.node_id]["text"] == "final"
    assert len(backend.calls) == SMALL_BUDGET                   # drafter once + finisher once
    assert ctx.run_hops == SMALL_BUDGET                         # the skipped re-entry is free
    assert any(e.event_type == "agent_skip" for e in ctx.trace)


async def test_pause_after_survives_a_checkpoint_round_trip() -> None:
    executor, backend, drafter, finisher = await _pause_after_graph()
    ctx = await executor.run(drafter.node_id, "write")
    restored = ExecutionContext.from_snapshot(ctx.snapshot())
    done = await executor.resume(drafter.node_id, restored)
    assert done.outputs[finisher.node_id]["text"] == "final"
    assert len(backend.calls) == SMALL_BUDGET


async def test_unused_resume_records_do_not_leak_into_the_next_run() -> None:
    executor, backend, drafter, finisher = await _pause_after_graph()
    ctx = await executor.run(drafter.node_id, "write")
    ctx = await executor.resume(finisher.node_id, ctx)           # resumed elsewhere
    ctx = await executor.run(drafter.node_id, "again", execution_context=ctx)
    assert ctx.is_paused()                                      # the drafter really ran again
    assert len(backend.calls) == SMALL_BUDGET + 1


# ---------------------------------------------------------------------------
# 1c — event hooks
# ---------------------------------------------------------------------------

async def test_raising_hooks_are_logged_not_fatal(caplog: pytest.LogCaptureFixture) -> None:
    executor, agent = await _single_agent()

    def bad_sync(event: Any, ctx: Any) -> None:
        raise RuntimeError("sync boom")

    async def bad_async(event: Any, ctx: Any) -> None:
        raise RuntimeError("async boom")

    executor.add_event_hook(bad_sync)
    executor.add_event_hook(bad_async)
    with caplog.at_level(logging.WARNING):
        ctx = await executor.run(agent.node_id, "hi")
        assert await executor.drain_hooks(timeout=1)
    assert ctx.outputs[agent.node_id]["text"] == "ok"
    assert "event hook" in caplog.text
    assert "async event hook failed" in caplog.text


async def test_drain_hooks_waits_for_slow_hooks() -> None:
    executor, agent = await _single_agent()
    seen: list[str] = []

    async def slow(event: Any, ctx: Any) -> None:
        await asyncio.sleep(0.01)
        seen.append(event.event_type)

    executor.add_event_hook(slow)
    ctx = await executor.run(agent.node_id, "hi")
    assert await executor.drain_hooks(timeout=2)
    assert len(seen) == len(ctx.trace)


async def test_drain_hooks_reports_timeout() -> None:
    executor, agent = await _single_agent()
    release = asyncio.Event()

    async def stuck(event: Any, ctx: Any) -> None:
        await release.wait()

    executor.add_event_hook(stuck)
    await executor.run(agent.node_id, "hi")
    assert not await executor.drain_hooks(timeout=0.01)
    release.set()
    assert await executor.drain_hooks(timeout=1)
