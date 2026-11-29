"""Runnable local example: survive a restart with SQLite + auto-checkpointing.

A workflow pauses for human review, the "process" exits, and a brand-new store
and executor on the same file pick the session up from its latest checkpoint.

Run:
    python -m examples.durable_restart
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from yggdrasil_lm import AgentNode, GraphExecutor, SQLiteGraphStore
from yggdrasil_lm.testing import StubBackend, end_turn


async def run_demo(db_path: Path | None = None) -> str:
    db = db_path or Path(tempfile.mkdtemp()) / "workflow.db"
    review = AgentNode(name="Reviewer", pause_before=True, wait_for_input="Approve the refund?")

    # --- process 1: run until the workflow pauses, then exit -------------------
    store = SQLiteGraphStore(db)
    await store.upsert_node(review)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("Refund issued.")]))
    executor.default_auto_checkpoint = "pause"           # checkpoint whenever we pause
    ctx = await executor.run(review.node_id, "Customer asks for a refund.", state={"order": 42})
    session_id = ctx.session_id
    print(f"paused: {ctx.state.pending_pause.waiting_for if ctx.state.pending_pause else None}")
    await store.close()

    # --- process 2: a fresh store on the same file resumes the session ---------
    store = SQLiteGraphStore(db)
    executor = GraphExecutor(store, backend=StubBackend([end_turn("Refund issued.")]))
    restored = await executor.load_latest_checkpoint(session_id)
    assert restored is not None and restored.is_paused()
    restored.state.data["approval"] = {"approved": True}
    done = await executor.resume(review.node_id, restored)
    text: str = done.outputs[review.node_id]["text"]
    print(f"after restart: {text} (order {done.state.data['order']})")
    await store.close()
    return text


if __name__ == "__main__":
    asyncio.run(run_demo())
