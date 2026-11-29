"""Durable single-file graph store on the standard-library ``sqlite3``.

No extra dependency and no server: the whole graph — nodes, edges, checkpoints,
and the key-value side table used for leases and schedules — lives in one file
that survives restarts and can be shared by several worker processes.

All database work runs on one dedicated thread (``sqlite3`` connections are
thread-bound), so calls from the event loop never block it and are serialised
within a process. Writes across processes are coordinated by SQLite's own file
lock (``BEGIN IMMEDIATE`` + WAL), which is what makes :meth:`compare_and_set`
safe for multi-worker leases.

``vector_search`` is brute-force cosine in Python — fine at agent scale
(thousands of embedded nodes), not a vector database.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from yggdrasil_lm.core.edges import Edge, EdgeType
from yggdrasil_lm.core.nodes import AnyNode, Node, NodeType, node_from_dict
from yggdrasil_lm.core.store import GraphStore, _cosine, _normalize

_T = TypeVar("_T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    node_id     TEXT PRIMARY KEY,
    node_type   TEXT NOT NULL,
    group_id    TEXT,
    domain_type TEXT,
    origin      TEXT,
    seq         INTEGER,
    data        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS nodes_group  ON nodes(group_id);
CREATE INDEX IF NOT EXISTS nodes_type   ON nodes(node_type);
CREATE INDEX IF NOT EXISTS nodes_origin ON nodes(group_id, origin, seq);
CREATE TABLE IF NOT EXISTS edges (
    edge_id   TEXT PRIMARY KEY,
    src_id    TEXT NOT NULL,
    dst_id    TEXT NOT NULL,
    edge_type TEXT NOT NULL,
    group_id  TEXT,
    relation  TEXT,
    data      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS edges_src ON edges(src_id, edge_type);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst_id, edge_type);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# SQL fragments selected by `direction` in get_edges.
_DIRECTION_SQL: dict[str, str] = {
    "out": "src_id = ?",
    "in": "dst_id = ?",
}
_BOTH_DIRECTIONS_SQL = "(src_id = ? OR dst_id = ?)"
_BUSY_TIMEOUT_S = 30.0


def _node_row(node: Node) -> tuple[Any, ...]:
    seq = node.attributes.get("seq")
    return (
        node.node_id, str(node.node_type), node.group_id, node.domain_type,
        node.attributes.get("origin"), seq if isinstance(seq, int) else None,
        node.model_dump_json(),
    )


def _edge_row(edge: Edge) -> tuple[Any, ...]:
    return (
        edge.edge_id, edge.src_id, edge.dst_id, str(edge.edge_type),
        edge.group_id, edge.relation, edge.model_dump_json(),
    )


def _where(clauses: list[tuple[str, Any]]) -> tuple[str, list[Any]]:
    """`[(sql, param), ...]` with None params dropped → (`WHERE ...`, params)."""
    active = [(sql, param) for sql, param in clauses if param is not None]
    if not active:
        return "", []
    return " WHERE " + " AND ".join(sql for sql, _ in active), [p for _, p in active]


class SQLiteGraphStore(GraphStore):
    """Durable graph store in a single SQLite file (``":memory:"`` for tests)."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ygg-sqlite")
        self._conn: sqlite3.Connection | None = None
        self._closed = False

    # ------------------------------------------------------------------
    # Connection plumbing — every DB call runs on the single worker thread
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(
                self.path, timeout=_BUSY_TIMEOUT_S, isolation_level=None,
                check_same_thread=False,
            )
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            self._conn = conn
        return self._conn

    async def _run(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        if self._closed:
            raise RuntimeError("SQLiteGraphStore is closed")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, lambda: fn(self._connect()))

    async def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[tuple[Any, ...]]:
        args = list(params)
        return await self._run(lambda c: c.execute(sql, args).fetchall())

    async def _execute(self, sql: str, params: Iterable[Any] = ()) -> None:
        args = list(params)
        await self._run(lambda c: c.execute(sql, args))

    async def close(self) -> None:
        if self._closed:
            return
        if self._conn is not None:
            conn = self._conn
            await asyncio.get_running_loop().run_in_executor(self._pool, conn.close)
            self._conn = None
        self._closed = True
        self._pool.shutdown(wait=True)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    async def upsert_node(self, node: Node) -> None:
        await self._execute(
            "INSERT OR REPLACE INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?)", _node_row(node),
        )

    async def upsert_edge(self, edge: Edge) -> None:
        await self._execute(
            "INSERT OR REPLACE INTO edges VALUES (?, ?, ?, ?, ?, ?, ?)", _edge_row(edge),
        )

    async def delete_node(self, node_id: str) -> None:
        def _delete(c: sqlite3.Connection) -> None:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM edges WHERE src_id = ? OR dst_id = ?", (node_id, node_id))
            c.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
            c.execute("COMMIT")
        await self._run(_delete)

    async def delete_edge(self, edge_id: str) -> None:
        await self._execute("DELETE FROM edges WHERE edge_id = ?", (edge_id,))

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    async def get_node(self, node_id: str) -> AnyNode | None:
        rows = await self._rows("SELECT data FROM nodes WHERE node_id = ?", (node_id,))
        return node_from_dict(json.loads(rows[0][0])) if rows else None

    async def get_edge(self, edge_id: str) -> Edge | None:
        rows = await self._rows("SELECT data FROM edges WHERE edge_id = ?", (edge_id,))
        return Edge.model_validate_json(rows[0][0]) if rows else None

    async def get_edges(
        self,
        node_id: str,
        edge_type: EdgeType | None = None,
        direction: str = "out",
        only_valid: bool = True,
        relation: str | None = None,
    ) -> list[Edge]:
        endpoint = _DIRECTION_SQL.get(direction, _BOTH_DIRECTIONS_SQL)
        params: list[Any] = [node_id] * endpoint.count("?")
        where, extra = _where([
            ("edge_type = ?", None if edge_type is None else str(edge_type)),
            ("relation = ?", relation),
        ])
        sql = f"SELECT data FROM edges WHERE {endpoint}" + where.replace(" WHERE ", " AND ", 1)
        rows = await self._rows(sql, params + extra)
        edges = [Edge.model_validate_json(r[0]) for r in rows]
        return [e for e in edges if e.is_valid or not only_valid]

    async def neighbors(
        self,
        node_id: str,
        edge_type: EdgeType | None = None,
        depth: int = 1,
        only_valid: bool = True,
    ) -> list[AnyNode]:
        visited: set[str] = set()
        frontier: set[str] = {node_id}
        for _ in range(depth):
            next_frontier: set[str] = set()
            for nid in frontier:
                edges = await self.get_edges(nid, edge_type=edge_type, only_valid=only_valid)
                next_frontier.update(
                    other for e in edges
                    if (other := e.dst_id if e.src_id == nid else e.src_id) not in visited
                    and other != node_id
                )
            visited.update(frontier)
            frontier = next_frontier
        found = [await self.get_node(nid) for nid in frontier]
        return [n for n in found if n is not None and (n.is_valid or not only_valid)]

    async def list_nodes(
        self,
        node_type: NodeType | None = None,
        group_id: str | None = None,
        only_valid: bool = True,
        domain_type: str | None = None,
    ) -> list[AnyNode]:
        where, params = _where([
            ("node_type = ?", None if node_type is None else str(node_type)),
            ("group_id = ?", group_id),
            ("domain_type = ?", domain_type),
        ])
        rows = await self._rows(f"SELECT data FROM nodes{where} ORDER BY rowid", params)
        nodes = [node_from_dict(json.loads(r[0])) for r in rows]
        return [n for n in nodes if n.is_valid or not only_valid]

    async def list_edges(
        self,
        edge_type: EdgeType | None = None,
        group_id: str | None = None,
        only_valid: bool = True,
        relation: str | None = None,
    ) -> list[Edge]:
        where, params = _where([
            ("edge_type = ?", None if edge_type is None else str(edge_type)),
            ("group_id = ?", group_id),
            ("relation = ?", relation),
        ])
        rows = await self._rows(f"SELECT data FROM edges{where} ORDER BY rowid", params)
        edges = [Edge.model_validate_json(r[0]) for r in rows]
        return [e for e in edges if e.is_valid or not only_valid]

    async def vector_search(
        self,
        embedding: list[float],
        node_types: list[NodeType] | None = None,
        top_k: int = 10,
        only_valid: bool = True,
    ) -> list[tuple[AnyNode, float]]:
        q = _normalize(embedding)
        candidates = [
            n for n in await self.list_nodes(only_valid=only_valid)
            if n.embedding and (not node_types or n.node_type in node_types)
        ]
        scored = [(n, _cosine(q, n.embedding or [])) for n in candidates]
        return sorted(scored, key=lambda pair: pair[1], reverse=True)[:top_k]

    # ------------------------------------------------------------------
    # Checkpoint index — served from the (group_id, origin, seq) index
    # ------------------------------------------------------------------

    async def list_checkpoints(self, session_id: str) -> list[AnyNode]:
        rows = await self._rows(
            "SELECT data FROM nodes WHERE group_id = ? AND origin = 'checkpoint' "
            "ORDER BY seq, rowid",
            (session_id,),
        )
        nodes = [node_from_dict(json.loads(r[0])) for r in rows]
        return [n for n in nodes if n.is_valid]

    # ------------------------------------------------------------------
    # Key-value side table
    # ------------------------------------------------------------------

    async def kv_get(self, key: str) -> Any | None:
        rows = await self._rows("SELECT value FROM kv WHERE key = ?", (key,))
        return json.loads(rows[0][0]) if rows else None

    async def kv_set(self, key: str, value: Any) -> None:
        await self._execute(
            "INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, json.dumps(value, default=str)),
        )

    async def kv_delete(self, key: str) -> None:
        await self._execute("DELETE FROM kv WHERE key = ?", (key,))

    async def kv_scan(self, prefix: str) -> dict[str, Any]:
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = await self._rows(
            "SELECT key, value FROM kv WHERE key LIKE ? ESCAPE '\\' ORDER BY key",
            (escaped + "%",),
        )
        return {k: json.loads(v) for k, v in rows}

    async def compare_and_set(self, key: str, expected: Any | None, new: Any | None) -> bool:
        def _swap(c: sqlite3.Connection) -> bool:
            c.execute("BEGIN IMMEDIATE")   # takes the write lock across processes
            try:
                row = c.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                if (None if row is None else json.loads(row[0])) != expected:
                    return False
                if new is None:
                    c.execute("DELETE FROM kv WHERE key = ?", (key,))
                else:
                    c.execute(
                        "INSERT OR REPLACE INTO kv VALUES (?, ?)",
                        (key, json.dumps(new, default=str)),
                    )
                return True
            finally:
                c.execute("COMMIT")
        return await self._run(_swap)
