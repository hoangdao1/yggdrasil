"""Phase 2 of the always-on plan: bounded growth via RetentionPolicy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from yggdrasil_lm.app import GraphApp
from yggdrasil_lm.core.executor import ExecutionContext, GraphExecutor, TraceEvent
from yggdrasil_lm.core.nodes import AgentNode, ContextNode, ExecutionPolicy, ToolNode
from yggdrasil_lm.core.retention import (
    TRACE_EVICTED_KEY,
    RetentionPolicy,
    apply_retention,
    idempotency_get,
    idempotency_put,
    prune_session,
    rotate_trace,
    session_checkpoints,
)
from yggdrasil_lm.core.store import NetworkXGraphStore
from yggdrasil_lm.testing import StubBackend, end_turn

TRACE_LIMIT = 50
SPAN_SIZE = 3
KEEP = 2
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _event(event_id: str, parent: str | None = None) -> TraceEvent:
    return TraceEvent(
        event_type="hop", session_id="s", node_id="n", node_name="n",
        timestamp=T0, payload={}, event_id=event_id, parent_event_id=parent,
    )


def _spans(count: int) -> list[TraceEvent]:
    """`count` top-level spans of SPAN_SIZE events: root, child, grandchild."""
    events: list[TraceEvent] = []
    for i in range(count):
        events += [_event(f"r{i}"), _event(f"c{i}", f"r{i}"), _event(f"g{i}", f"c{i}")]
    return events


# ---------------------------------------------------------------------------
# Trace rotation
# ---------------------------------------------------------------------------

def test_rotation_evicts_whole_spans_oldest_first() -> None:
    ctx = ExecutionContext(query="", retention=RetentionPolicy(trace_limit=TRACE_LIMIT))
    ctx.trace = _spans(1000)
    evicted = rotate_trace(ctx)
    assert len(ctx.trace) <= TRACE_LIMIT
    assert len(ctx.trace) % SPAN_SIZE == 0               # no torn spans
    ids = {e.event_id for e in ctx.trace}
    assert all(e.parent_event_id is None or e.parent_event_id in ids for e in ctx.trace)
    assert "r999" in ids and "r0" not in ids             # newest kept, oldest gone
    assert ctx.state.metadata[TRACE_EVICTED_KEY] == evicted


def test_rotation_never_tears_the_newest_span() -> None:
    ctx = ExecutionContext(query="", retention=RetentionPolicy(trace_limit=1))
    ctx.trace = _spans(1)
    assert rotate_trace(ctx) == 0
    assert len(ctx.trace) == SPAN_SIZE


async def test_long_reused_context_stays_within_trace_limit() -> None:
    store = NetworkXGraphStore()
    agent = AgentNode(name="Bot")
    await store.upsert_node(agent)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    executor.default_retention = RetentionPolicy(trace_limit=TRACE_LIMIT)

    ctx = await executor.run(agent.node_id, "first")
    for i in range(100):
        ctx = await executor.run(agent.node_id, f"t{i}", execution_context=ctx)
    assert len(ctx.trace) <= TRACE_LIMIT
    assert ctx.state.metadata[TRACE_EVICTED_KEY] > 0


# ---------------------------------------------------------------------------
# Idempotency cache
# ---------------------------------------------------------------------------

def test_idempotency_ttl_with_injected_clock() -> None:
    ctx = ExecutionContext(query="", retention=RetentionPolicy(idempotency_ttl_seconds=60))
    idempotency_put(ctx, "k", "v", now=lambda: T0)
    assert idempotency_get(ctx, "k", now=lambda: T0 + timedelta(seconds=30)) == (True, "v")
    assert idempotency_get(ctx, "k", now=lambda: T0 + timedelta(seconds=61)) == (False, None)
    assert "k" not in ctx.state.idempotency_cache


def test_idempotency_lru_keeps_recently_used() -> None:
    ctx = ExecutionContext(query="", retention=RetentionPolicy(idempotency_limit=2))
    idempotency_put(ctx, "a", 1)
    idempotency_put(ctx, "b", 2)
    idempotency_get(ctx, "a")          # touch a → b is now least recent
    idempotency_put(ctx, "c", 3)
    assert set(ctx.state.idempotency_cache) == {"a", "c"}


def test_apply_retention_sweeps_expired_entries() -> None:
    ctx = ExecutionContext(query="", retention=RetentionPolicy(idempotency_ttl_seconds=1))
    idempotency_put(ctx, "old", 1, now=lambda: T0)
    apply_retention(ctx, now=lambda: T0 + timedelta(seconds=5))
    assert ctx.state.idempotency_cache == {}


def test_legacy_cache_entries_without_timestamps_are_served() -> None:
    ctx = ExecutionContext(query="", retention=RetentionPolicy(idempotency_ttl_seconds=1))
    ctx.state.idempotency_cache["legacy"] = "value"
    assert idempotency_get(ctx, "legacy") == (True, "value")


async def test_tool_idempotency_cache_still_dedupes() -> None:
    calls: list[Any] = []
    store = NetworkXGraphStore()
    tool = ToolNode(
        name="t", callable_ref="t.fn", is_async=False,
        execution_policy=ExecutionPolicy(idempotency_key="auto"),
    )
    await store.upsert_node(tool)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    executor.register_tool("t.fn", lambda payload: calls.append(payload) or "done")
    ctx = ExecutionContext(query="q", retention=RetentionPolicy(idempotency_limit=10))
    first = await executor._execute_tool(tool, ctx, {"x": 1})
    second = await executor._execute_tool(tool, ctx, {"x": 1})
    assert first == second == "done"
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Outputs scope
# ---------------------------------------------------------------------------

async def test_run_scoped_outputs_are_cleared_per_fresh_run() -> None:
    store = NetworkXGraphStore()
    a, b = AgentNode(name="A"), AgentNode(name="B")
    for n in (a, b):
        await store.upsert_node(n)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    ctx = await executor.run(a.node_id, "x", retention=RetentionPolicy(outputs_scope="run"))
    ctx = await executor.run(b.node_id, "y", execution_context=ctx)
    assert set(ctx.outputs) == {b.node_id}

    keep = await executor.run(a.node_id, "x")
    keep = await executor.run(b.node_id, "y", execution_context=keep)
    assert set(keep.outputs) == {a.node_id, b.node_id}   # default unchanged


# ---------------------------------------------------------------------------
# Checkpoints
# ---------------------------------------------------------------------------

async def test_checkpoint_retention_keeps_newest_k_and_their_blobs() -> None:
    store = NetworkXGraphStore()
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    ctx = ExecutionContext(query="q", retention=RetentionPolicy(checkpoints_per_session=KEEP))
    ctx.state.data["big"] = "x" * 500
    made = [await executor.checkpoint_context(ctx, max_inline_chars=100) for _ in range(5)]

    kept = await session_checkpoints(store, ctx.session_id)
    assert [n.node_id for n in kept] == [c.node_id for c in made[-KEEP:]]
    blobs = [
        n for n in await store.list_nodes(group_id=ctx.session_id)
        if n.attributes.get("origin") == "checkpoint_blob"
    ]
    assert {b.attributes["checkpoint_id"] for b in blobs} == {c.node_id for c in made[-KEEP:]}
    assert ctx.state.data["big"] == "x" * 500      # live context never sees blob refs
    restored = await executor.load_checkpoint(made[-1].node_id)
    assert restored.state.data["big"] == "x" * 500
    assert restored.retention.checkpoints_per_session == KEEP


async def test_prune_session_hard_deletes_checkpoints_and_aged_runtime_nodes() -> None:
    store = NetworkXGraphStore()
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    ctx = ExecutionContext(query="q")
    for _ in range(3):
        await executor.checkpoint_context(ctx)
    old = ContextNode(
        name="r", group_id=ctx.session_id, attributes={"origin": "runtime"},
        valid_at=T0,
    )
    await store.upsert_node(old)
    dropped = await prune_session(
        store, ctx.session_id, keep_checkpoints=1,
        runtime_nodes_older_than=timedelta(days=1), hard=True,
    )
    assert dropped == 3  # noqa: PLR2004 — two checkpoints + one runtime node
    assert await store.get_node(old.node_id) is None
    assert len(await session_checkpoints(store, ctx.session_id)) == 1


def test_default_policy_adds_nothing_to_snapshots() -> None:
    assert "retention" not in ExecutionContext(query="q").snapshot()


async def test_graph_app_retention_reaches_new_contexts() -> None:
    app = GraphApp(
        backend=StubBackend([end_turn("ok")]),
        retention=RetentionPolicy(trace_limit=TRACE_LIMIT),
    )
    agent = await app.add_agent("Bot")
    ctx = await app.run(agent, "hi")
    assert ctx.retention.trace_limit == TRACE_LIMIT


def test_viz_summary_reports_rotated_events() -> None:
    from yggdrasil_lm.viz.server import _ctx_summary

    ctx = ExecutionContext(query="q", retention=RetentionPolicy(trace_limit=TRACE_LIMIT))
    ctx.trace = _spans(100)
    rotate_trace(ctx)
    assert _ctx_summary(ctx)["trace_evicted_count"] == ctx.state.metadata[TRACE_EVICTED_KEY] > 0
