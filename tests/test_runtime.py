"""Phase 5 of the always-on plan: leases, ingress queues, scheduler, AgentRuntime."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from yggdrasil_lm.app import GraphApp
from yggdrasil_lm.backends.llm import LLMBackend, LLMResponse
from yggdrasil_lm.backends.sqlite import SQLiteGraphStore
from yggdrasil_lm.core.nodes import ApprovalNode
from yggdrasil_lm.core.store import NetworkXGraphStore
from yggdrasil_lm.runtime import (
    AgentRuntime,
    CronError,
    CronSpec,
    InboundMessage,
    LeaseHeld,
    LeaseLost,
    LeaseManager,
    MemoryIngress,
    RuntimeLimits,
    RuntimeOverloaded,
    RuntimeStopped,
    Session,
)
from yggdrasil_lm.testing import end_turn

QUEUED_INPUTS = 50
SLA_SECONDS = 60


class SlowBackend(LLMBackend):
    """Async backend that sleeps per call and records peak concurrency."""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.active = 0
        self.peak = 0
        self.seen: list[str] = []

    async def chat(self, model: str, system: str, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]], max_tokens: int = 8096) -> LLMResponse:
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            last = messages[-1]["content"]
            self.seen.append(str(last))
            return end_turn(f"re: {last}")
        finally:
            self.active -= 1

    def extend_messages(self, messages: list[dict[str, Any]], response: LLMResponse,
                        tool_results: list[Any]) -> list[dict[str, Any]]:
        return messages

    def to_tool_schema(self, tool: Any) -> dict[str, Any]:
        return {}


class FakeClock:
    def __init__(self, start: float | None = None) -> None:
        self.now = start if start is not None else time.time()

    def __call__(self) -> float:
        return self.now


async def _app(store: Any = None, delay: float = 0.0) -> tuple[GraphApp, Any, SlowBackend]:
    backend = SlowBackend(delay)
    app = GraphApp(store=store or NetworkXGraphStore(), backend=backend)
    agent = await app.add_agent("Bot")
    return app, agent, backend


# ---------------------------------------------------------------------------
# Leases
# ---------------------------------------------------------------------------

async def test_lease_is_exclusive_until_expiry() -> None:
    store, clock = NetworkXGraphStore(), FakeClock(1000.0)
    a = LeaseManager(store, "a", ttl_s=10, clock=clock)
    b = LeaseManager(store, "b", ttl_s=10, clock=clock)
    lease = await a.acquire("s")
    assert lease is not None
    assert await b.acquire("s") is None
    assert (await b.holder("s") or {})["owner"] == "a"
    assert await a.acquire("s") is not None              # re-entrant for the owner
    clock.now += 11                                      # a stalled past its ttl
    assert await b.holder("s") is None
    taken = await b.acquire("s")
    assert taken is not None
    assert await a.renew(a.held["s"]) is None            # a learns it lost the lease
    await b.release(taken)
    assert await store.kv_get(LeaseManager.key("s")) is None


async def test_hold_raises_lease_held_for_a_busy_session() -> None:
    store = NetworkXGraphStore()
    a, b = LeaseManager(store, "a"), LeaseManager(store, "b")
    async with a.hold("s"):
        with pytest.raises(LeaseHeld, match="leased by 'a'"):
            async with b.hold("s"):
                pass
    async with b.hold("s") as lease:                     # released on exit
        assert lease.owner == "b"


async def test_lost_lease_cancels_the_run_without_checkpointing() -> None:
    app, agent, _ = await _app(delay=0.5)
    manager = LeaseManager(app.store, "w1", ttl_s=0.06)
    session = await Session.open(app.executor, "s", agent.node_id, guard=manager.guard())

    async def steal() -> None:
        await asyncio.sleep(0.02)
        await app.store.kv_set(
            LeaseManager.key("s"), {"owner": "w2", "token": "x", "expires_at": time.time() + 60},
        )

    thief = asyncio.ensure_future(steal())
    with pytest.raises(LeaseLost):
        await session.send("hello")
    await thief
    assert await app.store.list_checkpoints("s") == []
    assert session._stale


async def test_session_reloads_when_another_worker_moved_it_on() -> None:
    app, agent, _ = await _app()
    m1, m2 = LeaseManager(app.store, "w1"), LeaseManager(app.store, "w2")
    s1 = await Session.open(app.executor, "s", agent.node_id, guard=m1.guard())
    s2 = await Session.open(app.executor, "s", agent.node_id, guard=m2.guard())
    await s1.send("one")
    await s2.send("two")             # s2 reloads s1's checkpoint first
    await s1.send("three")           # and s1 reloads s2's
    contents = [m["content"] for m in s1.history if m["role"] == "user"]
    assert contents == ["one", "two", "three"]
    assert any(e.event_type == "lease" for e in s1.ctx.trace)


# ---------------------------------------------------------------------------
# AgentRuntime — queues
# ---------------------------------------------------------------------------

async def test_inputs_for_one_session_run_in_order() -> None:
    app, agent, backend = await _app(delay=0.001)
    async with AgentRuntime(app, entry=agent) as runtime:
        futures = [await runtime.submit("s", f"m{i}") for i in range(QUEUED_INPUTS)]
        await asyncio.gather(*futures)
        assert backend.seen == [f"m{i}" for i in range(QUEUED_INPUTS)]
        assert backend.peak == 1
        ctx = await runtime.ask("other", "hi")             # sessions are independent
        assert ctx.session_id == "other"


async def test_back_pressure_and_stopped_runtime() -> None:
    app, agent, _ = await _app(delay=0.2)
    runtime = AgentRuntime(app, entry=agent, limits=RuntimeLimits(max_queue_per_session=1))
    with pytest.raises(RuntimeStopped):
        await runtime.submit("s", "x")
    await runtime.start(tick=False)
    first = await runtime.submit("s", "a")
    await asyncio.sleep(0.01)                          # worker picked up "a"
    await runtime.submit("s", "b")                     # fills the queue
    with pytest.raises(RuntimeOverloaded):
        await runtime.submit("s", "c")
    await first
    await runtime.stop()

    capped = AgentRuntime(app, entry=agent, limits=RuntimeLimits(max_sessions=1))
    await capped.start(tick=False)
    await capped.ask("one", "x")
    with pytest.raises(RuntimeOverloaded, match="session cap"):
        await capped.submit("two", "x")
    await capped.stop()


async def test_two_workers_never_run_a_session_concurrently(tmp_path: Path) -> None:
    db = tmp_path / "shared.db"
    store_a, store_b = SQLiteGraphStore(db), SQLiteGraphStore(db)
    app_a, agent, backend = await _app(store_a, delay=0.2)
    app_b = GraphApp(store=store_b, backend=backend)
    rt_a = AgentRuntime(app_a, entry=agent, worker_id="a")
    rt_b = AgentRuntime(app_b, entry=agent.node_id, worker_id="b")
    await rt_a.start(tick=False)
    await rt_b.start(tick=False)
    results = await asyncio.gather(
        rt_a.ask("shared", "from a"), rt_b.ask("shared", "from b"), return_exceptions=True,
    )
    assert backend.peak == 1
    assert sum(isinstance(r, LeaseHeld) for r in results) == 1
    await rt_b.ask("shared", "later from b")             # free again afterwards
    for rt in (rt_a, rt_b):
        await rt.stop()
    await store_a.close()
    await store_b.close()


async def test_ingress_source_health_and_idle_eviction() -> None:
    app, agent, backend = await _app()
    runtime = AgentRuntime(app, entry=agent, limits=RuntimeLimits(idle_session_s=0))
    await runtime.start(tick=False)
    source = MemoryIngress()
    pump = runtime.attach(source)
    await source.put(InboundMessage("s", "via ingress"))
    await source.close()
    await pump
    for _ in range(50):
        if backend.seen:
            break
        await asyncio.sleep(0.01)
    assert backend.seen == ["via ingress"]
    health = runtime.health()
    assert health["ready"] and health["active_sessions"] == 1
    await asyncio.sleep(0.01)
    await runtime._evict_idle()
    await asyncio.sleep(0.05)
    assert runtime.health()["active_sessions"] == 0
    assert await app.store.list_checkpoints("s")         # closed with a checkpoint
    await runtime.stop()
    assert not runtime.health()["ready"]


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def test_cron_parsing_and_next_fire() -> None:
    base = datetime(2026, 1, 1, 10, 7, tzinfo=UTC)           # a Thursday
    assert CronSpec.parse("*/15 * * * *").next_after(base) == base.replace(minute=15)
    assert CronSpec.parse("0 9 * * *").next_after(base) == datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    friday, sunday, monday = 2, 6, 5   # Jan 2 is a Friday; Python weekday 6 is Sunday
    assert CronSpec.parse("30 8 * * 1-5").next_after(base).day == friday
    assert CronSpec.parse("0 0 * * 0").next_after(base).weekday() == sunday
    assert CronSpec.parse("0 0 * * 7").next_after(base).weekday() == sunday  # 7 is Sunday too
    # Both day fields restricted → either may match (the 15th OR a Monday).
    assert CronSpec.parse("0 0 15 * 1").next_after(base).day == monday       # Mon Jan 5
    assert CronSpec.parse("0 12 1,15 3 *").next_after(base) == datetime(2026, 3, 1, 12, tzinfo=UTC)
    for bad in ("* * *", "61 * * * *", "*/0 * * * *", "a * * * *"):
        with pytest.raises(CronError):
            CronSpec.parse(bad)
    with pytest.raises(CronError, match="never fires"):
        CronSpec.parse("0 0 30 2 *").next_after(base)


async def test_cron_schedule_fires_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "cron.db"
    clock = FakeClock(datetime(2026, 1, 1, 10, 0, 30, tzinfo=UTC).timestamp())
    app, agent, backend = await _app(SQLiteGraphStore(db))
    rt = AgentRuntime(app, entry=agent, clock=clock)
    await rt.start(tick=False)
    schedule_id = await rt.every("s", "ping", cron="* * * * *")
    assert await rt.tick() == 0                               # not due yet
    await rt.stop()
    await app.store.close()

    store2 = SQLiteGraphStore(db)
    app2 = GraphApp(store=store2, backend=backend)
    rt2 = AgentRuntime(app2, entry=agent.node_id, clock=clock)
    await rt2.start(tick=False)
    clock.now += 60
    assert await rt2.tick() == 1
    assert await rt2.tick() == 0                              # advanced to the next minute
    await rt2.call("s", lambda s: asyncio.sleep(0))           # wait for the queued run
    assert backend.seen == ["ping"]
    schedules = await rt2.scheduler.list_schedules()
    assert schedules[schedule_id]["last_fired_at"] == clock.now
    await rt2.scheduler.cancel(schedule_id)
    assert await rt2.scheduler.list_schedules() == {}
    await rt2.stop()
    await store2.close()


async def test_one_shot_schedule_fires_once() -> None:
    clock = FakeClock()
    app, agent, backend = await _app()
    async with AgentRuntime(app, entry=agent, clock=clock) as rt:
        await rt.schedule("s", "wake up", at=datetime.fromtimestamp(clock.now + 5, UTC))
        clock.now += 10
        assert await rt.tick() == 1
        assert await rt.tick() == 0
        await rt.call("s", lambda s: asyncio.sleep(0))
    assert backend.seen == ["wake up"]


async def test_overdue_approval_escalates_exactly_once_across_workers(tmp_path: Path) -> None:
    db = tmp_path / "approvals.db"
    clock = FakeClock()
    store_a, store_b = SQLiteGraphStore(db), SQLiteGraphStore(db)
    app_a, agent, backend = await _app(store_a)
    approval = ApprovalNode(
        name="Manager", approved_target_id=agent.node_id,
        sla_seconds=SLA_SECONDS, escalation_target="director",
    )
    await store_a.upsert_node(approval)
    rt_a = AgentRuntime(app_a, entry=approval, worker_id="a", clock=clock)
    rt_b = AgentRuntime(GraphApp(store=store_b, backend=backend), entry=approval.node_id,
                        worker_id="b", clock=clock)
    await rt_a.start(tick=False)
    await rt_b.start(tick=False)

    ctx = await rt_a.ask("deal-1", "approve the deal")
    (task_id,) = ctx.state.inbox
    assert await rt_a.tick() + await rt_b.tick() == 0         # not overdue yet
    clock.now += SLA_SECONDS + 5
    assert await rt_a.tick() + await rt_b.tick() == 1         # exactly one worker claims
    await rt_a.call("deal-1", lambda s: asyncio.sleep(0))
    await rt_b.call("deal-1", lambda s: asyncio.sleep(0))

    restored = await app_a.executor.load_latest_checkpoint("deal-1")
    assert restored is not None
    task = restored.state.inbox[task_id]
    assert task.assigned_to == "director" and task.metadata.get("escalated_at")
    assert any(e.event_type == "schedule" for e in restored.trace)
    clock.now += SLA_SECONDS
    assert await rt_a.tick() + await rt_b.tick() == 0         # never escalates twice

    done = await rt_a.approve("deal-1", task_id, approver="director")
    assert done.state.inbox[task_id].status == "approved"
    for rt in (rt_a, rt_b):
        await rt.stop()
    await store_a.close()
    await store_b.close()


async def test_runtime_without_kv_store_disables_leases() -> None:
    class NoKV(NetworkXGraphStore):
        async def kv_get(self, key: str) -> Any:
            raise NotImplementedError

    app, agent, _ = await _app(NoKV())
    async with AgentRuntime(app, entry=agent) as rt:
        await rt.ask("s", "hi")
        assert rt.health()["leases_held"] == 0
        assert rt._use_leases is False


# ---------------------------------------------------------------------------
# CLI daemon helpers
# ---------------------------------------------------------------------------

async def test_daemon_serves_json_lines_and_health() -> None:
    from yggdrasil_lm.runtime.__main__ import serve_health, serve_lines

    app, agent, _ = await _app()
    out: list[dict[str, Any]] = []

    async def lines() -> Any:
        for raw in ('{"session_id": "s", "query": "hi"}\n', "\n", "not json\n"):
            yield raw

    async with AgentRuntime(app, entry=agent) as rt:
        await serve_lines(rt, lines(), out.append)
        server = await serve_health(rt, 0)
        port = server.sockets[0].getsockname()[1]
        for path, expect in ((b"/healthz", b"200 OK"), (b"/nope", b"404")):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET " + path + b" HTTP/1.1\r\n\r\n")
            await writer.drain()
            response = await reader.read()
            writer.close()
            assert expect in response
        server.close()
    assert {"session_id": "s", "text": "re: hi", "paused": False} in out
    assert any("bad input line" in o.get("error", "") for o in out)
