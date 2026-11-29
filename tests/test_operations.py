"""Phase 6 of the always-on plan: cancellation, budgets, live config, health, migrations."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from yggdrasil_lm.app import GraphApp
from yggdrasil_lm.backends.llm import _usage
from yggdrasil_lm.core.budget import Budget, BudgetExceeded, UsageLedger
from yggdrasil_lm.core.executor import ExecutionOptions, GraphExecutor
from yggdrasil_lm.core.history import _clip_for_history
from yggdrasil_lm.core.migration import MigrationRegistry, MigrationRequired, rename_node_id
from yggdrasil_lm.core.nodes import AgentNode, ToolNode
from yggdrasil_lm.core.store import NetworkXGraphStore
from yggdrasil_lm.runtime import AgentRuntime
from yggdrasil_lm.testing import RecordingBackend, StubBackend, end_turn

USAGE = {"input_tokens": 60, "output_tokens": 20}


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

async def test_cancelled_run_is_checkpointed_and_resumable() -> None:
    store = NetworkXGraphStore()
    started = asyncio.Event()

    async def slow_tool(payload: dict[str, Any]) -> str:
        started.set()
        await asyncio.sleep(10)
        return "never"

    tool = ToolNode(name="slow", callable_ref="slow")
    await store.upsert_node(tool)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    executor.register_tool("slow", slow_tool)

    run = asyncio.ensure_future(
        executor.run(tool.node_id, "go", options=ExecutionOptions(auto_checkpoint="both")),
    )
    await started.wait()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    checkpoints = [n for n in await store.list_nodes() if n.attributes.get("origin") == "checkpoint"]
    assert len(checkpoints) == 1
    restored = await executor.load_checkpoint(checkpoints[0].node_id)
    assert restored.state.status == "interrupted"
    assert restored.trace[-1].payload["error_type"] == "cancelled"

    executor.register_tool("slow", lambda payload: "done")
    tool.is_async = False
    await store.upsert_node(tool)
    done = await executor.resume(tool.node_id, restored)
    assert done.outputs[tool.node_id] == "done"


async def test_cancel_without_auto_checkpoint_writes_nothing() -> None:
    store = NetworkXGraphStore()
    tool = ToolNode(name="slow", callable_ref="slow")
    await store.upsert_node(tool)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    executor.register_tool("slow", lambda payload: asyncio.sleep(10))
    run = asyncio.ensure_future(executor.run(tool.node_id, "go"))
    await asyncio.sleep(0.01)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert await store.list_nodes(node_type=None, group_id=None) == [tool]


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------

async def test_context_budget_stops_runaway_spending() -> None:
    app = GraphApp(
        backend=StubBackend([end_turn("ok", usage=USAGE)]),
        budget=Budget(tokens_per_window=200),
    )
    agent = await app.add_agent("Bot")
    ctx = await app.run(agent, "1")
    ctx = await app.run(agent, "2", execution_context=ctx)
    ctx = await app.run(agent, "3", execution_context=ctx)        # 160 used → still allowed
    assert ctx.state.metadata["usage"] == {"input_tokens": 180, "output_tokens": 60, "calls": 3}
    with pytest.raises(BudgetExceeded) as info:
        await app.run(agent, "4", execution_context=ctx)
    assert info.value.what == "token" and info.value.retry_after_s > 0
    snap = ctx.snapshot()
    assert snap["budget"]["tokens_per_window"] == 200  # noqa: PLR2004


def test_ledger_window_rolls_over() -> None:
    ledger = UsageLedger()
    budget = Budget(calls_per_window=2, window_s=60)
    ledger.add(10, now=0)
    ledger.add(10, now=10)
    with pytest.raises(BudgetExceeded, match="call budget"):
        ledger.check(budget, now=30)
    ledger.check(budget, now=65)            # first call aged out
    assert len(ledger.entries) == 1


async def test_runtime_budget_spans_sessions() -> None:
    app = GraphApp(backend=StubBackend([end_turn("ok", usage=USAGE)]))
    agent = await app.add_agent("Bot")
    async with AgentRuntime(app, entry=agent, budget=Budget(tokens_per_window=100)) as rt:
        await rt.ask("a", "hi")
        await rt.ask("b", "hi")                                    # 80 < 100: allowed
        with pytest.raises(BudgetExceeded):
            await rt.ask("c", "hi")
        assert rt.health()["window_tokens"] == 160  # noqa: PLR2004


async def test_intent_inference_spends_from_the_budget() -> None:
    def respond(model: str, system: str, messages: Any, tools: Any) -> Any:
        is_router = model == app.executor._router_model and not tools
        return end_turn('{"intent": "escalate"}' if is_router else "hmm", usage=USAGE)

    app = GraphApp(backend=StubBackend(respond))
    target = await app.add_agent("Target")
    agent = await app.add_agent("Triage", routing_table={"escalate": target.node_id})
    target_id, agent_id = target.node_id, agent.node_id
    ctx = await app.run(agent, "help")
    # Triage turn + router classification + Target turn: all three are recorded.
    assert ctx.state.metadata["usage"]["calls"] == 3  # noqa: PLR2004
    assert target_id in ctx.outputs

    app.executor.default_budget = Budget(calls_per_window=1)
    with pytest.raises(BudgetExceeded, match="call budget"):
        await app.run(agent_id, "help")                         # the router call is refused


async def test_summary_compaction_is_skipped_when_the_budget_is_spent() -> None:
    from yggdrasil_lm.core.history import SummaryCompactor

    app = GraphApp(backend=StubBackend([end_turn("ok", usage=USAGE)]), budget=Budget(calls_per_window=1))
    agent = await app.add_agent("Bot")
    session = await app.session("s", agent, compactor=SummaryCompactor(max_tokens=1, keep_recent=1))
    ctx = await session.send("hello there")                     # the run's call spends the budget
    assert ctx.state.metadata["usage"]["calls"] == 1             # no summary call was made
    assert [m["role"] for m in session.history] == ["user", "assistant"]   # kept as is


def test_backend_usage_is_normalised() -> None:
    anthropic = SimpleNamespace(usage=SimpleNamespace(input_tokens=5, output_tokens=7))
    openai = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=4))
    assert _usage(anthropic, "input_tokens", "output_tokens") == {"input_tokens": 5, "output_tokens": 7}
    assert _usage(openai, "prompt_tokens", "completion_tokens") == {"input_tokens": 3, "output_tokens": 4}
    assert _usage(SimpleNamespace(), "a", "b") == {}


async def test_recordings_round_trip_usage(tmp_path: Any) -> None:
    path = tmp_path / "rec.json"
    recorder = RecordingBackend(StubBackend([end_turn("hi", usage=USAGE)]), path)
    await recorder.chat("m", "", [{"role": "user", "content": "x"}], [])
    replay = StubBackend.from_recording(path)
    assert (await replay.chat("m", "", [], [])).usage == USAGE


# ---------------------------------------------------------------------------
# Live configuration
# ---------------------------------------------------------------------------

def test_history_and_model_defaults_follow_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "z" * 300
    assert _clip_for_history(text) == text
    monkeypatch.setenv("YGG_HISTORY_ELIDE_CHARS", "100")
    assert len(_clip_for_history(text)) < len(text)          # no restart needed
    monkeypatch.setenv("YGG_HISTORY_ELIDE_CHARS", "not-a-number")
    assert _clip_for_history(text) == text                   # bad value → default

    monkeypatch.setenv("YGG_DEFAULT_AGENT_MODEL", "my-model")
    monkeypatch.setenv("YGG_DEFAULT_ROUTER_MODEL", "my-router")
    assert AgentNode(name="a").model == "my-model"
    assert GraphExecutor(NetworkXGraphStore(), backend=StubBackend([]))._router_model == "my-router"


# ---------------------------------------------------------------------------
# Graph-version migrations
# ---------------------------------------------------------------------------

async def _paused_v1_checkpoint() -> tuple[NetworkXGraphStore, str, str]:
    store = NetworkXGraphStore()
    old = AgentNode(name="Gate", pause_before=True)
    await store.upsert_node(old)
    app = GraphApp(store=store, backend=StubBackend([end_turn("ok")]), graph_version="v1")
    ctx = await app.run(old, "go")
    checkpoint = await app.executor.checkpoint_context(ctx)
    return store, old.node_id, checkpoint.node_id


async def test_checkpoint_migrates_across_versions_and_resumes() -> None:
    store, old_id, checkpoint_id = await _paused_v1_checkpoint()
    new = AgentNode(name="Gate v3", pause_before=True)
    await store.upsert_node(new)
    await store.delete_node(old_id)

    app = GraphApp(store=store, backend=StubBackend([end_turn("migrated")]), graph_version="v3")
    app.register_migration("v1", "v2", lambda ctx: None)
    app.register_migration("v2", "v3", lambda ctx: rename_node_id(ctx, old_id, new.node_id))
    ctx = await app.executor.load_checkpoint(checkpoint_id)
    assert ctx.state.graph_version == "v3"
    migration = next(e for e in ctx.trace if e.event_type == "migration")
    assert [s["to"] for s in migration.payload["steps"]] == ["v2", "v3"]
    assert app.executor.inspect_resume(ctx).ok
    done = await app.executor.resume(new.node_id, ctx)
    assert done.outputs[new.node_id]["text"] == "migrated"


async def test_missing_migration_blocks_resume() -> None:
    store, old_id, checkpoint_id = await _paused_v1_checkpoint()
    app = GraphApp(store=store, backend=StubBackend([end_turn("x")]), graph_version="v9")
    ctx = await app.executor.load_checkpoint(checkpoint_id)
    readiness = app.executor.inspect_resume(ctx)
    assert "graph_version" in readiness.unrecoverable and not readiness.ok
    with pytest.raises(MigrationRequired, match="v1"):
        await app.executor.resume(old_id, ctx)


def test_migration_registry_finds_shortest_path() -> None:
    reg = MigrationRegistry()
    noop = lambda ctx: None
    reg.register("a", "b", noop)
    reg.register("b", "c", noop)
    reg.register("a", "c", noop)
    assert [(s, d) for s, d, _ in reg.path("a", "c") or []] == [("a", "c")]
    assert reg.path("a", "a") == []
    assert reg.path("c", "a") is None


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

async def test_runtime_metrics_are_observable() -> None:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from yggdrasil_lm.exporters.metrics import register_runtime_metrics

    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    app = GraphApp(backend=StubBackend([end_turn("ok")]))
    agent = await app.add_agent("Bot")
    async with AgentRuntime(app, entry=agent, worker_id="w1") as rt:
        register_runtime_metrics(rt, meter)
        await rt.ask("s", "hi")
        data = reader.get_metrics_data()
    names = {
        m.name: m.data.data_points[0].value
        for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics
    }
    assert names["ygg.runtime.active_sessions"] == 1
    assert "ygg.runtime.oldest_pause_age" not in names        # None → not reported
