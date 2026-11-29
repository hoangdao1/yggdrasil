"""Phase 3 of the always-on plan: durable storage and auto-checkpointing.

The store contract tests run against every GraphStore that ships in core.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from yggdrasil_lm.backends.sqlite import SQLiteGraphStore
from yggdrasil_lm.core.edges import Edge, EdgeType
from yggdrasil_lm.core.executor import ExecutionContext, ExecutionOptions, GraphExecutor
from yggdrasil_lm.core.nodes import AgentNode, ContextNode, NodeType
from yggdrasil_lm.core.store import GraphStore, NetworkXGraphStore
from yggdrasil_lm.testing import StubBackend, end_turn

CONCURRENT_WRITES = 50


@pytest.fixture(params=["networkx", "sqlite-memory", "sqlite-file"])
async def store(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[GraphStore]:
    factories = {
        "networkx": NetworkXGraphStore,
        "sqlite-memory": lambda: SQLiteGraphStore(":memory:"),
        "sqlite-file": lambda: SQLiteGraphStore(tmp_path / "ygg.db"),
    }
    s: GraphStore = factories[request.param]()
    yield s
    await s.close()


# ---------------------------------------------------------------------------
# GraphStore contract
# ---------------------------------------------------------------------------

async def test_node_round_trip_keeps_subclass(store: GraphStore) -> None:
    agent = AgentNode(name="Bot", system_prompt="hi", group_id="g")
    await store.upsert_node(agent)
    got = await store.get_node(agent.node_id)
    assert isinstance(got, AgentNode) and got.system_prompt == "hi"
    assert await store.get_node("missing") is None


async def test_edges_by_direction_type_and_relation(store: GraphStore) -> None:
    a, b, c = (ContextNode(name=n) for n in "abc")
    for n in (a, b, c):
        await store.upsert_node(n)
    e1 = Edge(edge_type=EdgeType.DELEGATES_TO, src_id=a.node_id, dst_id=b.node_id)
    e2 = Edge.relates(c.node_id, a.node_id, relation="checks")
    for e in (e1, e2):
        await store.upsert_edge(e)

    assert [e.edge_id for e in await store.get_edges(a.node_id)] == [e1.edge_id]
    assert [e.edge_id for e in await store.get_edges(a.node_id, direction="in")] == [e2.edge_id]
    assert len(await store.get_edges(a.node_id, direction="both")) == 2  # noqa: PLR2004
    assert await store.get_edges(a.node_id, edge_type=EdgeType.HAS_TOOL) == []
    rel = await store.get_edges(a.node_id, direction="in", relation="checks")
    assert [e.edge_id for e in rel] == [e2.edge_id]
    assert (await store.get_edge(e1.edge_id)) == e1
    assert [n.node_id for n in await store.neighbors(a.node_id)] == [b.node_id]
    assert len(await store.list_edges(edge_type=EdgeType.DELEGATES_TO)) == 1


async def test_delete_node_removes_its_edges(store: GraphStore) -> None:
    a, b = ContextNode(name="a"), ContextNode(name="b")
    for n in (a, b):
        await store.upsert_node(n)
    edge = Edge(edge_type=EdgeType.DELEGATES_TO, src_id=a.node_id, dst_id=b.node_id)
    await store.upsert_edge(edge)
    await store.delete_node(a.node_id)
    assert await store.get_node(a.node_id) is None
    assert await store.get_edges(b.node_id, direction="in") == []


async def test_expire_hides_from_valid_reads(store: GraphStore) -> None:
    node = ContextNode(name="n", group_id="g")
    await store.upsert_node(node)
    await store.expire_node(node.node_id)
    assert await store.list_nodes(group_id="g") == []
    assert len(await store.list_nodes(group_id="g", only_valid=False)) == 1


async def test_list_filters_and_vector_search(store: GraphStore) -> None:
    near = ContextNode(name="near", embedding=[1.0, 0.0], domain_type="doc")
    far = ContextNode(name="far", embedding=[0.0, 1.0])
    await store.upsert_node(near)
    await store.upsert_node(far)
    await store.upsert_node(AgentNode(name="agent"))
    assert len(await store.list_nodes(node_type=NodeType.CONTEXT)) == 2  # noqa: PLR2004
    assert [n.name for n in await store.list_nodes(domain_type="doc")] == ["near"]
    ranked = await store.vector_search([1.0, 0.1], top_k=1)
    assert ranked[0][0].name == "near"


async def test_kv_and_compare_and_set(store: GraphStore) -> None:
    assert await store.kv_get("k") is None
    assert await store.compare_and_set("k", None, {"owner": "a"})
    assert not await store.compare_and_set("k", None, {"owner": "b"})
    assert await store.compare_and_set("k", {"owner": "a"}, {"owner": "b"})
    assert await store.kv_get("k") == {"owner": "b"}
    assert await store.compare_and_set("k", {"owner": "b"}, None)
    assert await store.kv_get("k") is None

    await store.kv_set("sched:1", 1)
    await store.kv_set("sched:2", 2)
    await store.kv_set("sched_x", 3)          # `_` must not act as a LIKE wildcard
    assert await store.kv_scan("sched:") == {"sched:1": 1, "sched:2": 2}
    await store.kv_delete("sched:1")
    assert await store.kv_scan("sched:") == {"sched:2": 2}


async def test_compare_and_set_is_exclusive_under_concurrency(store: GraphStore) -> None:
    winners = await asyncio.gather(*[
        store.compare_and_set("lease", None, {"owner": i}) for i in range(CONCURRENT_WRITES)
    ])
    assert sum(winners) == 1


async def test_concurrent_upserts(store: GraphStore) -> None:
    nodes = [ContextNode(name=str(i), group_id="g") for i in range(CONCURRENT_WRITES)]
    await asyncio.gather(*[store.upsert_node(n) for n in nodes])
    assert len(await store.list_nodes(group_id="g")) == CONCURRENT_WRITES


# ---------------------------------------------------------------------------
# NetworkX persistence helpers
# ---------------------------------------------------------------------------

async def test_networkx_from_dict_works_inside_a_running_loop(tmp_path: Path) -> None:
    store = NetworkXGraphStore()
    agent = AgentNode(name="Bot")
    await store.upsert_node(agent)
    await store.kv_set("k", [1, 2])
    path = tmp_path / "graph.json"
    await store.save(path)
    loaded = await NetworkXGraphStore.load(path)
    assert isinstance(await loaded.get_node(agent.node_id), AgentNode)
    assert await loaded.kv_get("k") == [1, 2]


async def test_sqlite_store_rejects_use_after_close() -> None:
    store = SQLiteGraphStore()
    await store.close()
    await store.close()                       # idempotent
    with pytest.raises(RuntimeError, match="closed"):
        await store.get_node("x")


async def test_store_without_kv_raises_not_implemented() -> None:
    from yggdrasil_lm.core.store import GraphStore as Base

    class Minimal(NetworkXGraphStore):
        kv_get = Base.kv_get
        compare_and_set = Base.compare_and_set

    with pytest.raises(NotImplementedError):
        await Minimal().kv_get("k")
    with pytest.raises(NotImplementedError):
        await Minimal().compare_and_set("k", None, 1)


# ---------------------------------------------------------------------------
# Checkpoint index + auto-checkpointing + restart
# ---------------------------------------------------------------------------

async def test_latest_checkpoint_orders_by_seq(store: GraphStore) -> None:
    executor = GraphExecutor(store, backend=StubBackend([end_turn("ok")]))
    ctx = ExecutionContext(query="q")
    first = await executor.checkpoint_context(ctx)
    ctx.state.data["n"] = 2
    second = await executor.checkpoint_context(ctx)
    assert [n.node_id for n in await store.list_checkpoints(ctx.session_id)] == [
        first.node_id, second.node_id,
    ]
    restored = await executor.load_latest_checkpoint(ctx.session_id)
    assert restored is not None and restored.state.data["n"] == 2  # noqa: PLR2004
    assert await executor.load_latest_checkpoint("nobody") is None


async def test_auto_checkpoint_on_pause_and_run_end(store: GraphStore) -> None:
    gate = AgentNode(name="Gate", pause_before=True)
    await store.upsert_node(gate)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("done")]))

    ctx = await executor.run(gate.node_id, "go", options=ExecutionOptions(auto_checkpoint="both"))
    assert ctx.is_paused()
    assert len(await store.list_checkpoints(ctx.session_id)) == 1
    ctx = await executor.resume(gate.node_id, ctx)       # mode travels with the context
    assert len(await store.list_checkpoints(ctx.session_id)) == 2  # noqa: PLR2004

    executor.default_auto_checkpoint = "pause"
    other = await executor.run(gate.node_id, "go")
    assert len(await store.list_checkpoints(other.session_id)) == 1
    other = await executor.resume(gate.node_id, other)
    assert len(await store.list_checkpoints(other.session_id)) == 1  # run_end not enabled


async def test_restart_resumes_from_the_file(tmp_path: Path) -> None:
    db = tmp_path / "restart.db"
    gate = AgentNode(name="Gate", pause_before=True)

    store = SQLiteGraphStore(db)
    await store.upsert_node(gate)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("finished")]))
    executor.default_auto_checkpoint = "pause"
    paused = await executor.run(gate.node_id, "go", state={"ticket": 7})
    session_id = paused.session_id
    await store.close()                                    # "process exits"

    store2 = SQLiteGraphStore(db)
    executor2 = GraphExecutor(store2, backend=StubBackend([end_turn("finished")]))
    restored = await executor2.load_latest_checkpoint(session_id)
    assert restored is not None and restored.is_paused()
    done = await executor2.resume(gate.node_id, restored)
    assert done.outputs[gate.node_id]["text"] == "finished"
    assert done.state.data["ticket"] == 7  # noqa: PLR2004
    await store2.close()


def test_snapshot_carries_a_version() -> None:
    snap = ExecutionContext(query="q").snapshot()
    assert snap["snapshot_version"] == 2  # noqa: PLR2004
    del snap["snapshot_version"], snap["auto_checkpoint"]
    assert ExecutionContext.from_snapshot(snap).auto_checkpoint == "off"   # v1 loads
