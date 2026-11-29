"""Runnable local example: an always-on runtime serving several sessions.

- inputs for one session run in order (a per-session queue)
- each operation holds the session's lease (safe with several workers)
- a durable cron schedule and an approval deadline fire from the scheduler
- health() reports load; stop() drains in-flight work

Run:
    python -m examples.always_on_runtime
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

from yggdrasil_lm import AgentRuntime, ApprovalNode, GraphApp, RuntimeLimits, SQLiteGraphStore
from yggdrasil_lm.testing import StubBackend, end_turn

SLA_SECONDS = 60


async def run_demo(db_path: Path | None = None) -> dict[str, object]:
    db = db_path or Path(tempfile.mkdtemp()) / "runtime.db"
    now = [time.time()]                                   # a controllable clock for the demo

    app = GraphApp(store=SQLiteGraphStore(db), backend=StubBackend([end_turn("on it")]))
    agent = await app.add_agent("Assistant")
    approval = ApprovalNode(
        name="Manager", approved_target_id=agent.node_id,
        sla_seconds=SLA_SECONDS, escalation_target="director",
    )
    await app.store.upsert_node(approval)

    runtime = AgentRuntime(
        app, entry=agent, worker_id="worker-1",
        limits=RuntimeLimits(tick_s=0.05), clock=lambda: now[0],
    )
    async with runtime:
        # Ordered, concurrent-safe inputs for many sessions.
        replies = await asyncio.gather(
            *(runtime.ask(f"user-{i}", f"hello from {i}") for i in range(3)),
        )
        print(f"{len(replies)} sessions answered")

        # A durable cron trigger: fires through the same queue.
        await runtime.every("user-0", "daily digest", cron="* * * * *")
        now[0] += 61
        print(f"scheduler queued {await runtime.tick()} job(s)")

        # An approval that nobody decides escalates once its SLA passes.
        approvals = AgentRuntime(app, entry=approval, worker_id="worker-2", clock=lambda: now[0])
        await approvals.start(tick=False)
        ctx = await approvals.ask("deal-7", "approve the deal")
        (task_id,) = ctx.state.inbox
        now[0] += SLA_SECONDS + 1
        await approvals.tick()
        await approvals.call("deal-7", lambda s: asyncio.sleep(0))
        restored = await app.executor.load_latest_checkpoint("deal-7")
        assert restored is not None
        task = restored.state.inbox[task_id]
        print(f"approval escalated to: {task.assigned_to}")
        await approvals.stop()

        health = runtime.health()
        print(f"health: {health['active_sessions']} sessions, queue depth {health['queue_depth']}")
    await app.store.close()
    return {"replies": len(replies), "escalated_to": task.assigned_to, "health": health}


if __name__ == "__main__":
    asyncio.run(run_demo())
