"""Graph-version migrations for checkpointed contexts.

A paused session can outlive a deploy. When the graph changes shape (a node is
renamed, split, or removed), a checkpoint written against the old graph may
reference node ids that no longer exist. Stamp graphs with a version
(``GraphApp(graph_version=...)``) and register small functions that rewrite a
restored context from one version to the next:

    app.register_migration("v1", "v2", lambda ctx: rename(ctx, "old_id", "new_id"))

``load_checkpoint`` runs the shortest chain of registered steps. When there is
no path, the context still loads — so it can be inspected — but it is marked
blocked: ``inspect_resume`` reports it and ``resume`` raises
:class:`MigrationRequired` instead of running against the wrong graph.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from yggdrasil_lm.core.executor import ExecutionContext

MigrationFn = Callable[["ExecutionContext"], None]
BLOCKED_KEY = "_migration_blocked"


class MigrationRequired(RuntimeError):
    """The context was written for a graph version with no migration path."""


class MigrationRegistry:
    def __init__(self) -> None:
        self._steps: dict[str, dict[str, MigrationFn]] = {}

    def register(self, from_version: str, to_version: str, fn: MigrationFn) -> None:
        self._steps.setdefault(from_version, {})[to_version] = fn

    def path(self, src: str, dst: str) -> list[tuple[str, str, MigrationFn]] | None:
        """Shortest chain of steps from ``src`` to ``dst`` (BFS), or None."""
        if src == dst:
            return []
        parents: dict[str, tuple[str, MigrationFn]] = {}
        queue = deque([src])
        while queue:
            current = queue.popleft()
            for nxt, fn in self._steps.get(current, {}).items():
                if nxt in parents or nxt == src:
                    continue
                parents[nxt] = (current, fn)
                if nxt == dst:
                    return _unwind(parents, src, dst)
                queue.append(nxt)
        return None


def _unwind(
    parents: dict[str, tuple[str, MigrationFn]], src: str, dst: str,
) -> list[tuple[str, str, MigrationFn]]:
    steps: list[tuple[str, str, MigrationFn]] = []
    node = dst
    while node != src:
        prev, fn = parents[node]
        steps.append((prev, node, fn))
        node = prev
    return steps[::-1]


def migrate_context(
    ctx: ExecutionContext, registry: MigrationRegistry, target: str,
) -> list[dict[str, Any]]:
    """Bring ``ctx`` to ``target``; returns the applied steps (marks ctx blocked if none)."""
    source = ctx.state.graph_version
    steps = registry.path(source, target)
    if steps is None:
        ctx.state.metadata[BLOCKED_KEY] = {"from": source, "to": target}
        return []
    for _src, dst, fn in steps:
        fn(ctx)
        ctx.state.graph_version = dst
    ctx.state.metadata.pop(BLOCKED_KEY, None)
    return [{"from": src, "to": dst} for src, dst, _ in steps]


def ensure_resumable(ctx: ExecutionContext) -> None:
    blocked = ctx.state.metadata.get(BLOCKED_KEY)
    if blocked:
        raise MigrationRequired(
            f"context is for graph {blocked['from']!r}; no migration to {blocked['to']!r} "
            "is registered (GraphApp.register_migration)"
        )


def rename_node_id(ctx: ExecutionContext, old: str, new: str) -> None:
    """Common migration step: a node's id changed — rewrite every reference to it."""
    if old in ctx.outputs:
        ctx.outputs[new] = ctx.outputs.pop(old)
    pause = ctx.state.pending_pause
    if pause is not None and pause.node_id == old:
        pause.node_id = new
    for task in ctx.state.inbox.values():
        if task.node_id == old:
            task.node_id = new
    consumed = ctx.state.metadata.get("_consumed_pauses") or []
    ctx.state.metadata["_consumed_pauses"] = [new if c == old else c for c in consumed]
    if ctx.state.data.get("_last_node_id") == old:
        ctx.state.data["_last_node_id"] = new
