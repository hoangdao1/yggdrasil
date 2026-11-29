"""Session-scoped long-term memory stored in the graph.

A memory is a ``ContextNode`` whose ``group_id`` is the session id and whose
``origin`` is ``"runtime"``, so the executor's ``ContextNavigator`` injects it
into that session's agents automatically — and never into another session's.
``kind="memory"`` marks it so housekeeping (``prune_session``) keeps it.

Writes are explicit (the agent calls ``remember``, or code calls
``Session.remember``); nothing is extracted automatically, so every memory is
traceable to a deliberate act.
"""

from __future__ import annotations

from typing import Any

from yggdrasil_lm.core.nodes import ContextNode
from yggdrasil_lm.core.store import GraphStore

MEMORY_KIND = "memory"

REMEMBER_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "fact": {"type": "string", "description": "A durable fact worth remembering."},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["fact"],
}


async def write_memory(
    store: GraphStore, session_id: str, fact: str, *, tags: list[str] | None = None,
) -> ContextNode:
    node = ContextNode(
        name="Memory",
        description=fact[:80],
        content=fact,
        group_id=session_id,
        tags=list(tags or []),
        source="memory",
        attributes={"origin": "runtime", "kind": MEMORY_KIND},
    )
    await store.upsert_node(node)
    return node


async def list_memories(store: GraphStore, session_id: str) -> list[ContextNode]:
    nodes = await store.list_nodes(group_id=session_id)
    return [
        n for n in nodes
        if isinstance(n, ContextNode) and n.attributes.get("kind") == MEMORY_KIND
    ]


async def remember(
    input: dict[str, Any], *, store: GraphStore, session_id: str,
) -> dict[str, Any]:
    """Tool: persist ``input["fact"]`` as a memory of the current session."""
    fact = str(input.get("fact", "")).strip()
    if not fact:
        return {"error": "fact required"}
    node = await write_memory(store, session_id, fact, tags=input.get("tags"))
    return {"remembered": fact, "memory_id": node.node_id}
