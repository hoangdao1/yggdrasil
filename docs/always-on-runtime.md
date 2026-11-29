# Always-On Runtime

Run one agent graph as a long-lived service: many sessions, inputs arriving over
days, memory that survives restarts, and several workers sharing one store.

This guide covers the runtime layer (`yggdrasil_lm.runtime`) and the
features underneath it. For a single conversation, start with
[Sessions](sessions.md). For one workflow that pauses and resumes, see
[Long-running workflows](long-running-workflows.md).

## The pieces

| Need | Use | Module |
|---|---|---|
| A conversation that keeps its history | `Session` / `app.session(...)` | `runtime/session.py` |
| State that survives a restart | `SQLiteGraphStore` + checkpoints | `backends/sqlite.py` |
| Contexts that don't grow forever | `RetentionPolicy` | `core/retention.py` |
| Ordered inputs per session, many sessions | `AgentRuntime` | `runtime/runtime.py` |
| Two workers, one store, no double-runs | session leases | `runtime/leases.py` |
| Timers, cron, approval deadlines | `Scheduler` (inside `AgentRuntime`) | `runtime/scheduler.py` |
| Spending ceilings | `Budget` | `core/budget.py` |
| Deploying a changed graph under paused sessions | migrations | `core/migration.py` |
| Load and liveness | `runtime.health()`, OTel gauges | `exporters/metrics.py` |

## Quick start

```python
import asyncio
from yggdrasil_lm import AgentRuntime, GraphApp, RetentionPolicy, SQLiteGraphStore

async def main():
    app = GraphApp(
        store=SQLiteGraphStore("ygg.db"),
        retention=RetentionPolicy(trace_limit=2_000, idempotency_limit=10_000),
    )
    agent = await app.add_agent("Assistant", system_prompt="You are helpful.")

    async with AgentRuntime(app, entry=agent, worker_id="w1") as runtime:
        runtime.install_signal_handlers()          # SIGTERM drains in-flight work
        ctx = await runtime.ask("user-42", "hello")
        print(ctx.outputs[agent.node_id]["text"])

asyncio.run(main())
```

Runnable, offline: `python -m examples.always_on_runtime`.

## AgentRuntime

```python
runtime = AgentRuntime(
    app,                       # GraphApp or GraphExecutor
    entry=agent,               # node (or node_id) every session starts from
    worker_id="w1",            # lease owner; unique per process
    limits=RuntimeLimits(...), # queues, concurrency, ttl, tick, shutdown grace
    budget=Budget(...),        # optional ceiling across all sessions
    session_kwargs={...},      # passed to Session.open (compactor, keep_checkpoints, ...)
)
await runtime.start()          # or: async with runtime
```

| Method | What it does |
|---|---|
| `await runtime.submit(sid, query)` | queue an input, get a future |
| `await runtime.ask(sid, query)` | submit and wait for the `ExecutionContext` |
| `await runtime.resume(sid, state_updates=...)` | continue a paused session |
| `await runtime.approve(sid, task_id, approver=...)` | decide an approval |
| `await runtime.call(sid, op)` | run `op(session)` in the session's queue, under its lease |
| `runtime.attach(source)` | consume an `IngressSource` (async iterator of `InboundMessage`) |
| `await runtime.schedule(sid, query, at=dt)` | one-shot input at a time |
| `await runtime.every(sid, query, cron="0 9 * * 1-5")` | recurring input |
| `await runtime.tick()` | fire due schedules and deadlines now (the tick loop calls this) |
| `runtime.health()` | liveness/readiness and load figures |
| `await runtime.stop()` | drain, cancel stragglers, flush hooks, release leases |

### Ordering and back-pressure

Each session has its own queue and worker task, so inputs for one session run
strictly in order and a message arriving mid-run waits its turn. Different
sessions run concurrently, up to `RuntimeLimits.max_concurrent_runs`.

A full queue (`max_queue_per_session`) or session table (`max_sessions`) raises
`RuntimeOverloaded`. Submitting before `start()` or after `stop()` raises
`RuntimeStopped`. Sessions idle for `idle_session_s` are checkpointed and
evicted. They reload from the store on their next input.

### Multiple workers

Point several `AgentRuntime`s (one per process) at the same
`SQLiteGraphStore` file. Every operation holds the session's **lease**, a
record in the store's key-value table that is taken with an atomic
compare-and-set and renewed by a heartbeat every `lease_ttl_s / 3`.

- If another worker holds the lease, the operation fails with `LeaseHeld`.
  Route the session back to its owner, or retry.
- When a worker takes a lease and finds a newer checkpoint than the one it
  holds in memory (another worker served the session in between), it reloads
  the session first.
- If a heartbeat cannot renew the lease (the worker stalled past the ttl and
  someone else took over), the in-flight run is cancelled with `LeaseLost` and
  **no checkpoint is written**, because the new owner's state wins.

Leases need a store with `compare_and_set`: `SQLiteGraphStore` works across
processes, and `NetworkXGraphStore` within one process. Neo4j does not
support it yet. On a store without key-value support the runtime logs a
warning and runs without leases or durable schedules.

Routing a session to the worker that owns it (sticky routing) is the job of
whatever sits in front of the runtime. The lease only guarantees safety, not
placement.

## Scheduler

Schedules are stored in the store (`schedule:<id>` keys), so they survive
restarts and every worker sees them. A due schedule is **claimed** with
compare-and-set before it fires, so it fires on one worker only, even when
several tick at the same moment. Fired inputs go through the session's queue,
so they respect ordering and leases.

Cron is the 5-field subset (`minute hour day-of-month month day-of-week`)
with `*`, `*/n`, `a-b`, `a-b/n` and lists. Day-of-week 0 and 7 are Sunday.
When both day fields are restricted, a day matches if either one does. All
times are UTC.

### Approval deadlines

`ApprovalNode(sla_seconds=..., escalation_target="director")` gives its task a
`due_at`. After each operation the runtime records the session's earliest
pending deadline. When it passes, one worker claims it and the session
**escalates**: the task is reassigned to `escalation_target`, stamped
`escalated_at`, and `schedule` and `approval_task` events are traced. It
escalates once. The session stays paused, because escalation changes who must
decide, not the decision.

## Retention

A context that serves a session for weeks needs ceilings:

```python
RetentionPolicy(
    trace_limit=2_000,             # newest events kept; whole spans evicted oldest-first
    idempotency_limit=10_000,      # LRU size of the tool idempotency cache
    idempotency_ttl_seconds=86_400,
    outputs_scope="run",           # clear ctx.outputs at the start of each fresh run()
    checkpoints_per_session=3,     # prune older checkpoints (and their blobs)
    hard_delete_pruned=True,       # delete instead of soft-expiring
)
```

Set it on `GraphApp(retention=...)`, `executor.default_retention`, or per run
with `executor.run(..., retention=...)`. Retention is applied at the end of each
run and before each checkpoint, never in the middle of execution. Event hooks
received every event at emit time, so exporters still see the full history.
`ctx.state.metadata["_trace_evicted"]` counts what was rotated out.

`prune_session(store, session_id, keep_checkpoints=1, runtime_nodes_older_than=timedelta(days=30))`
does store housekeeping and keeps long-term memories.

## Budgets

```python
GraphApp(budget=Budget(tokens_per_window=2_000_000, calls_per_window=5_000, window_s=3600))
AgentRuntime(app, entry=agent, budget=Budget(tokens_per_window=50_000_000))  # all sessions
```

Token usage reported by the backend (`LLMResponse.usage`) is recorded on the
context after every LLM call the run makes: agent turns, intent inference
for routing, and session history summaries (through
`executor.metered_backend(ctx)`). A session whose budget is spent skips the
summary and compacts later. Lifetime totals are in
`ctx.state.metadata["usage"]`. Before each call the rolling window is checked;
when it is spent, `BudgetExceeded` is raised with `retry_after_s`.

A spent budget stops the run with an error rather than pausing it. Pausing
inside an agent's tool loop would throw away the loop's in-flight messages, so
a clean, retryable failure is the honest result. Money is not modelled; derive
cost from the token totals if you need it.

## Cancellation and shutdown

If a run is cancelled (shutdown, SIGTERM, a timeout around `ask`), the
executor marks the context `interrupted`, traces an `error` event with
`error_type="cancelled"`, and, when auto-checkpointing is on, writes a
checkpoint shielded from the cancellation. Another process can resume it from
the last completed hop. Side effects before the interruption are protected on
replay only by the tool's `execution_policy.idempotency_key`, so set one on
tools that must not run twice.

`runtime.stop()` and the SIGTERM handler do the following, in order:
1. Stop accepting input.
2. Let in-flight work finish within `shutdown_grace_s`.
3. Cancel anything still running.
4. Wait for async event hooks (`executor.drain_hooks`).
5. Close sessions with a final checkpoint.
6. Release leases.

## Graph-version migrations

```python
app = GraphApp(store=SQLiteGraphStore("ygg.db"), graph_version="2026-12-01")
app.register_migration("2026-11-01", "2026-12-01",
                       lambda ctx: rename_node_id(ctx, old_id, new_id))
```

New contexts are stamped with `graph_version`. `load_checkpoint` runs the
shortest chain of registered steps and traces a `migration` event. If no path
exists, the context still loads so you can inspect it, but `inspect_resume`
lists `graph_version` as unrecoverable and `resume` raises `MigrationRequired`
rather than running against the wrong graph.

## Health and metrics

`runtime.health()` returns `live`, `ready`, `uptime_s`, `active_sessions`,
`busy_sessions`, `queue_depth`, `leases_held`, `oldest_pause_age_s` and
`window_tokens`.

```python
from yggdrasil_lm.exporters.metrics import register_runtime_metrics
register_runtime_metrics(runtime)   # observable gauges on the global MeterProvider
```

## Standalone daemon

```bash
yggdrasil-runtime --store ygg.db --entry <node-id> --health-port 8081
```

`python -m yggdrasil_lm.runtime` runs the same thing.

The daemon reads JSON lines on stdin (`{"session_id": ..., "query": ...}`) and
writes one result line per input. `GET /healthz` returns `health()`. The graph
must already be in the SQLite file. Real deployments usually embed
`AgentRuntime` behind their own HTTP or queue front end instead, using
`runtime.attach(source)`.

## Live configuration

The history-compaction knobs (`YGG_HISTORY_*`) and model defaults
(`YGG_DEFAULT_AGENT_MODEL`, `YGG_DEFAULT_ROUTER_MODEL`,
`YGG_DEFAULT_SUMMARY_MODEL`; see `yggdrasil_lm/defaults.py`) are read when
they are used, not at import time. A running process picks up changes without
a restart.

## Related docs

- [Sessions](sessions.md)
- [Long-running workflows](long-running-workflows.md)
- [Observability](observability.md)
