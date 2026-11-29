# Always-On Agents — Implementation Plan

Status: **implemented** (all six phases) · see [Implementation notes](#implementation-notes) for deviations

## Goal

Make Yggdrasil safe to run as a long-lived process: one agent graph serving
many sessions for days, taking a stream of inputs, keeping memory between them,
surviving restarts, and coordinating across workers.

Today the runtime is built for **one request → one run**, with pause /
checkpoint / resume (`docs/long-running-workflows.md`) as the long-running
escape hatch. This plan closes the gaps in six phases. Each phase is shippable
on its own and ends in a release; later phases build on earlier ones.

| Phase | Theme | Size | Depends on |
|---|---|---|---|
| 1 | Correctness fixes for long-lived contexts | S | — |
| 2 | Bounded growth (trace, caches, checkpoints) | S–M | 1 |
| 3 | Durable store + auto-checkpointing | M | 2 |
| 4 | `Session` API with persistent, compacted memory | M | 3 |
| 5 | Runtime daemon: ingress queue, leases, scheduler | L | 3, 4 |
| 6 | Lifecycle & operations (shutdown, budgets, config, health, migration) | M | 5 |

## Ground rules for every phase

- **Keep `executor.py` from growing.** It is already ~3,900 lines. New runtime
  behaviour goes in new modules (`yggdrasil_lm/core/retention.py`,
  `yggdrasil_lm/runtime/…`, `yggdrasil_lm/backends/sqlite.py`); the executor
  only gets narrow hooks.
- **Code-style gates apply** (`make check`): ≤80-line functions, ≤12
  branches, no magic numbers in comparisons, data-driven dispatch. Name every
  limit (`_DEFAULT_TRACE_LIMIT`, …).
- **Backwards compatible by default.** Every new behaviour is opt-in or has a
  default that matches today's results for single-shot `run()` calls. Snapshot
  format changes are additive and versioned (`"snapshot_version": 2`).
- **Hermetic tests.** Everything is tested with `StubBackend`; no live LLM.
  Time-based behaviour takes an injectable clock (`now: Callable[[], datetime]`).
- **Docs + example per phase.** Update `docs/long-running-workflows.md`,
  `API_REFERENCE.md`, `CLAUDE.md`, and add a runnable example covered by
  `tests/test_examples.py`.

---

## Phase 1 — Correctness fixes for long-lived contexts

Small, high-value bugs that bite as soon as a context is reused. One PR,
release as 0.1.23.

### 1a. Hop budget is per run, not per context lifetime

**Problem.** `ExecutionContext.hop_count` accumulates across every `run()` on
the same context; `run()` sets `max_hops` but never resets the counter
(`executor.py` `run`, checks in `_run_sequential` / `_run_parallel` /
`_run_topological`). A reused context dies after 20 total hops.

**Change.**
- Add `run_hops: int = 0` to `ExecutionContext`; all budget checks use
  `run_hops`. `hop_count` stays as the lifetime total (trace/stats only).
- `run()` resets `run_hops = 0` when it starts a *new* input. `resume()` must
  **not** reset it (a resume continues the same run), so `resume()` calls an
  internal `_run(…, fresh=False)`; public `run()` calls `_run(…, fresh=True)`.
- Sub-graph accounting (`_run_scoped_subgraph`, `max(ctx.max_hops - ctx.hop_count, 1)`)
  switches to `run_hops`.
- Snapshot: serialize `run_hops`; default to `hop_count` when absent (old
  checkpoints resume with identical behaviour).

**Tests.** Reusing one context for 25 single-hop runs succeeds; a resumed run
still respects the original budget; old-format snapshot round-trips.

### 1b. `resume()` must not mutate the shared graph

**Problem.** On a `pause_before` resume, `resume()` sets
`paused_node.pause_before = False` and upserts the node. In a multi-session
process this permanently disables that pause point for **every** session.

**Change.**
- On resume of a `pause_before`, record the consumed token in the context:
  `ctx.state.metadata.setdefault("_consumed_pauses", []).append(pause.node_id)`
  (scoped to this context only).
- `_agent_prescreen` skips the `pause_before` check when
  `node.node_id` is in the consumed list, and removes it (one-shot), so a later
  loop back to the same node pauses again.
- Delete the store write in `resume()`.

**Tests.** Two contexts paused on the same node: resuming one leaves the other
(and a brand-new run) still pausing; routing back into the node after resume
pauses again; the node in the store is unchanged.

### 1c. Async event hooks are tracked, logged, and drainable

**Problem.** `_emit` fires coroutine hooks with `asyncio.create_task` and drops
the reference — tasks can be garbage-collected and exceptions vanish.

**Change.**
- `GraphExecutor._hook_tasks: set[asyncio.Task]`; add on create, discard in a
  done-callback that logs `task.exception()` at `WARNING`.
- Sync hook exceptions are caught and logged too (today one bad hook kills the run).
- New `async def drain_hooks(self, timeout: float | None = None)` — awaits
  outstanding hook tasks. Used by tests now and by graceful shutdown in Phase 6.

**Tests.** A raising async hook logs and does not crash the run; `drain_hooks`
waits for a slow hook; a raising sync hook does not abort execution.

---

## Phase 2 — Bounded growth

Every per-context collection must have a ceiling. Release as 0.1.24.

### 2a. `RetentionPolicy`

New `yggdrasil_lm/core/retention.py`:

```python
@dataclass(frozen=True)
class RetentionPolicy:
    trace_limit: int | None = None          # keep last N events in memory
    idempotency_limit: int | None = None    # LRU entries
    idempotency_ttl_seconds: float | None = None
    outputs_scope: Literal["context", "run"] = "context"
    checkpoints_per_session: int | None = None
```

- `ExecutionContext.retention: RetentionPolicy` (default: all `None` → today's
  behaviour). `GraphApp(retention=…)` and `executor.run(…, retention=…)`.
- Applied at well-defined points only (end of each run, and before
  checkpointing) by a single `apply_retention(ctx)` function — never in the hot path.

### 2b. Trace rotation

- When `trace_limit` is set, events beyond the limit are evicted oldest-first.
  Evicted events are still delivered to event hooks at emit time, so OTel /
  custom sinks keep the full history.
- Keep span integrity: never evict an `agent_start` whose `agent_end` is still
  in memory (evict whole closed spans). Record `ctx.state.metadata["trace_evicted"]`
  count so `explain_run` / the viz UI can say "N earlier events rotated out".

### 2c. Idempotency cache eviction

- Store entries as `{"value": …, "at": iso}`; evict by TTL then LRU when
  limits are set. Reading old snapshots: bare values are treated as "no
  timestamp" and kept until LRU pressure.

### 2d. Run-scoped outputs

- `outputs_scope="run"` clears `ctx.outputs` (and `_last_node_id` /
  `_last_output`) at the start of each fresh run. Default stays `"context"`.
- Note: `_execute_tool` falls back to `list(ctx.outputs.values())[-1]` — confirm
  that behaviour is unchanged within a run.

### 2e. Checkpoint & runtime-node pruning

- `checkpoint_context()` tags checkpoints with a monotonic `seq` attribute;
  when `checkpoints_per_session` is set, expire (soft) older checkpoints for
  the session and their `$ygg_blob` nodes.
- New `async def prune_session(store, session_id, *, keep_checkpoints=1,
  expire_runtime_nodes_older_than=None)` next to `cleanup_session`.

**Tests.** 10,000-event run with `trace_limit=500` keeps ≤500 events and spans
are closed; idempotency TTL with an injected clock; checkpoint retention keeps
exactly K and their blobs; defaults produce byte-identical snapshots to today.

---

## Phase 3 — Durable store + auto-checkpointing

Release as 0.2.0 (new optional extra).

### 3a. `SQLiteGraphStore`

New `yggdrasil_lm/backends/sqlite.py`, optional extra `yggdrasil_lm[sqlite]`
(`aiosqlite`).

- Tables: `nodes(node_id PK, node_type, group_id, valid_to, data JSON)`,
  `edges(edge_id PK, src, dst, edge_type, valid_to, data JSON)`,
  `kv(key PK, value JSON)` (metadata, leases in Phase 5). Indexes on
  `(group_id)`, `(node_type)`, `(src, edge_type)`, `(dst, edge_type)`.
- Implements the full `GraphStore` ABC including `expire_*` and
  `vector_search` (brute-force cosine in Python; fine at agent scale, document
  the limit).
- WAL mode; one connection per store; explicit `async close()`; async context
  manager support.
- Run the existing store test-suite against both NetworkX and SQLite via a
  parametrized fixture.

### 3b. Fix `NetworkXGraphStore.from_dict`

It spins up its own event loop and breaks inside a running loop. Make
upserts in-memory sync helpers (`_upsert_node_sync`) and have `from_dict` use
them; add `async save(path)` / `async load(path)` convenience for JSON files.

### 3c. Checkpoint index + auto-checkpointing

- `GraphStore` gains two non-abstract defaults built on `list_nodes`:
  `latest_checkpoint(session_id)` and `list_checkpoints(session_id)`;
  SQLite overrides with an indexed query.
- `GraphExecutor.load_latest_checkpoint(session_id) -> ExecutionContext | None`.
- `ExecutionOptions.auto_checkpoint: Literal["off", "pause", "run_end", "both"]`
  (default `"off"`). When enabled, the executor checkpoints on pause and/or at
  the end of every run, then applies retention (2e).
- Add `"snapshot_version": 2` to snapshots; `from_snapshot` accepts v1.

**Tests.** Kill-and-restart simulation: run → auto-checkpoint → new store
instance on same file → `load_latest_checkpoint` → resume produces the same
result as an uninterrupted run. Concurrency smoke test on SQLite under
`asyncio.gather`.

---

## Phase 4 — `Session` API with persistent, compacted memory

Release as 0.2.1.

### 4a. API

New `yggdrasil_lm/runtime/session.py`, surfaced on `GraphApp`:

```python
session = await app.session("user-42", entry=agent)   # loads latest checkpoint or creates
ctx = await session.send("What did we decide yesterday?")
ctx.outputs[agent.node_id]["text"]
await session.approve(task_id, approver="mgr-1")       # resolves inbox + resumes
await session.close()                                  # final checkpoint
```

- `Session` owns one `ExecutionContext` per `session_id` and serializes access
  with an `asyncio.Lock` (single-process safety; cross-process comes in Phase 5).
- `send()` = append user turn → `run()` (fresh) → append assistant turn →
  retention → auto-checkpoint. If the context is paused, `send()` raises
  `SessionPausedError` with the pending pause, rather than silently running.
- `resume(state_updates=…)` wraps `executor.resume` for external callbacks.

### 4b. Conversation history

- History lives in `ctx.extra_messages` (already serialized in snapshots).
  The session appends `{"role": "user"}` / `{"role": "assistant"}` turns from
  the entry/exit agent's final text — not the inner tool loop.
- Cross-turn compaction via a pluggable `HistoryCompactor` protocol:
  - `ClipCompactor` — reuses the existing `_compact_history` clipping (default,
    no LLM).
  - `SummaryCompactor(model=…, max_tokens=…)` — when history exceeds a token
    budget, summarizes the oldest span into one `"Conversation summary so far"`
    message using the executor's backend. Summary call is traced
    (`context_inject`-style event) and recorded by `RecordingBackend` like any
    other call.
- Move `_compact_history` & helpers out of `executor.py` into
  `yggdrasil_lm/core/history.py` (pure move; re-export for compatibility).

### 4c. Long-term memory in the graph (opt-in)

- `Session(memory="graph")` materializes selected facts as `ContextNode`s with
  `group_id=session_id`, `attributes={"origin": "memory"}`, and connects them
  to the entry agent for this session only (via `ContextNavigator`'s runtime
  selection, not a global `HAS_CONTEXT` edge — avoids leaking memory across
  sessions).
- A `remember` tool (registered by `use_default_tools`) lets the agent write
  memory explicitly. No automatic extraction in v1 — keep it explicit and
  explainable.

**Tests.** 200-turn session stays under a token budget with `SummaryCompactor`
(StubBackend returns canned summaries); restart mid-conversation and the next
`send()` sees prior history; two sessions on one graph never see each other's
memory nodes; `send()` on a paused session raises.

---

## Phase 5 — Runtime daemon: ingress, leases, scheduler

New package `yggdrasil_lm/runtime/`. Release as 0.2.2. This is the biggest
phase; split into three PRs (5a → 5b → 5c).

### 5a. Leases (multi-worker safety)

```python
class LeaseManager:
    async def acquire(self, session_id, owner, ttl_s) -> Lease | None
    async def renew(self, lease) -> bool
    async def release(self, lease) -> None
```

- Backed by the store's `kv` (SQLite: `UPDATE … WHERE expires_at < now OR
  owner = ?` for atomic compare-and-set; NetworkX: in-process dict, documented
  as single-process only; Neo4j: a `:Lease` node with `MERGE` + condition).
- Add an optional `GraphStore.compare_and_set(key, expected, new)` with a
  default `NotImplementedError`; `LeaseManager` requires it.
- `Session` acquires a lease for the duration of each `send`/`resume`, renews
  via a heartbeat task, emits `lease` trace events (acquired / renewed /
  lost). Losing a lease mid-run cancels the run and does **not** checkpoint
  (the new owner's state wins).
- `resume_from_checkpoint` refuses to resume a session whose lease is held by
  another owner.

### 5b. Ingress queue

- `AgentRuntime` holds a `SessionRegistry` (LRU of live `Session` objects,
  evicting idle ones after checkpointing) and a per-session `asyncio.Queue`.
- `await runtime.submit(session_id, query) -> Future[ExecutionContext]`.
  One worker coroutine per active session drains its queue in order, so inputs
  arriving mid-run are serialized instead of racing on a mutable context.
- Back-pressure: `max_queue_per_session`, `max_concurrent_sessions`
  (semaphore). Overflow raises `RuntimeOverloaded`.
- Pluggable `IngressSource` protocol for external feeds (HTTP, queue, Slack…);
  ship only an in-memory source plus an example; adapters stay out of core.

### 5c. Scheduler

- `Scheduler` loop with an injectable clock and a tick interval.
- **Overdue approvals:** scan paused sessions (indexed by
  `attributes.pending_due_at` on the latest checkpoint) and act on
  `ApprovalTask.due_at`: reassign to `escalation_target`, emit `schedule`
  (fired) + `approval_task` events, and optionally route to an escalation node.
  This makes the existing `due_at` / `escalation_target` fields real.
- **Timers and cron triggers:** `runtime.schedule(session_id, query, at=…)` and
  `runtime.every(session_id, query, cron="…")`. Persist schedules in `kv` so they
  survive restarts; fire through the ingress queue (so they respect leases
  and ordering). Cron parsing: small built-in parser for the 5-field subset,
  no new dependency.
- Exactly-once-ish firing: a schedule entry is claimed with
  `compare_and_set` before firing; record `last_fired_at`.

### Entry point

```python
runtime = AgentRuntime(app, worker_id="w1", lease_ttl_s=30)
async with runtime:            # starts scheduler + heartbeat, drains on exit
    await runtime.submit("user-42", "hello")
```

Plus `python -m yggdrasil_lm.runtime --graph configs/… --store sqlite:///ygg.db`
for a minimal standalone daemon.

**Tests.** Two `AgentRuntime` instances on one SQLite file never run the same
session concurrently; 50 queued inputs process in order; overdue approval is
escalated exactly once across two workers with a fake clock; cron trigger fires
after restart; lease loss mid-run cancels without checkpointing.

---

## Phase 6 — Lifecycle & operations

Release as 0.2.3.

### 6a. Cancellation & graceful shutdown

- `run()` catches `asyncio.CancelledError`: emits an `error` event with
  `error_type="cancelled"`, marks `state.status = "interrupted"`, writes a
  checkpoint if auto-checkpointing is on, then re-raises.
- `inspect_resume` treats `"interrupted"` as resumable from the last completed
  hop (side effects before the interruption are protected by the idempotency
  cache — document which nodes need `idempotency_key` for safe replay).
- `AgentRuntime.__aexit__` / SIGTERM handler: stop ingress → wait for in-flight
  runs up to `shutdown_grace_s` → cancel the rest → `drain_hooks()` → release
  leases → close store.

### 6b. Rolling budgets

- `Budget(tokens_per_window, usd_per_window, window_s)` per session and per
  runtime; usage is already reported by the backends' `LLMResponse` — aggregate
  it in `ctx.state.metadata["usage"]`.
- On breach: pause the session with `reason="budget_exceeded"` (resumable when
  the window rolls) rather than failing.

### 6c. Runtime-reloadable config

- Replace import-time env reads (`_HISTORY_HEAD_KEEP`, `_HISTORY_RECENT_KEEP`,
  `_HISTORY_ELIDE_CHARS`, `_MAX_TOKEN_ESCALATIONS`, …) with a `RuntimeConfig`
  dataclass resolved at use time (same pattern as `_escalation_knobs()`), held
  on the executor and overridable per run.
- Centralize model defaults (`router_model="claude-haiku-4-5-20251001"`, agent
  defaults) in one `yggdrasil_lm/defaults.py`.

### 6d. Health & metrics

- `runtime.health()` → `{"live": True, "ready": bool, "active_sessions": …,
  "queue_depth": …, "oldest_pause_age_s": …, "leases_held": …}`.
- Export those as OTel metrics via `exporters/otel.py` (gauges/counters) when
  the OTel extra is installed; optional tiny HTTP `/healthz` in the CLI daemon.

### 6e. Graph-version migration

- `GraphApp(graph_version="2026-11-29")` stamps new contexts; on load, if the
  checkpoint's `graph_version` differs, run registered migrations
  (`app.register_migration("v1", "v2", fn)`), emit a `migration` event, and
  refuse to resume (`inspect_resume` reports it) when no path exists.
- Typical migration: remap renamed node IDs in `pending_pause`, `outputs`,
  `_consumed_pauses`.

**Tests.** SIGTERM during a slow tool call → checkpoint written → resume on a
fresh runtime completes; budget breach pauses and auto-resumes after the
window (fake clock); config change takes effect without restart; a v1
checkpoint migrates to v2 and resumes; missing migration blocks resume with a
clear reason.

---

## Docs & examples deliverables

| Phase | Docs | Example |
|---|---|---|
| 1 | `long-running-workflows.md`: reusing a context | — |
| 2 | new section "Retention" | — |
| 3 | `choose-backend.md`: SQLite store | `examples/durable_restart.py` |
| 4 | new `docs/sessions.md` | `examples/chat_session.py` |
| 5 | new `docs/always-on-runtime.md`; `repo-map.md` gains `runtime/` | `examples/always_on_runtime.py` |
| 6 | `observability.md`: health & metrics; migration guide | extend `always_on_runtime.py` |

`CLAUDE.md` gets a short "Always-on agents" section once Phase 5 lands.

## Risks & open questions

1. **Lease semantics on Neo4j** — needs a reliable compare-and-set; may ship
   SQLite + NetworkX first and mark Neo4j leases experimental.
2. **SummaryCompactor and recordings** — summaries change whenever prompts
   change, so recorded fixtures go stale more often. Keep `ClipCompactor` as the
   default.
3. **Replay after interruption** — tools without an idempotency key can run twice
   after a crash. Decide whether to warn at graph-build time for
   side-effecting tools without `idempotency_key`.
4. **Trace rotation vs. viz UI** — the UI assumes a complete trace; it needs a
   "rotated" marker and possibly loading older events from the exporter.
5. **Scope of `AgentRuntime`** — keep HTTP/queue adapters out of core? Proposed:
   yes; core ships protocols + in-memory source only.
6. **Executor refactor pressure** — `run()`/`resume()` changes in Phase 1 and
   cancellation in Phase 6 touch the same entry points; land Phase 1's
   `_run(fresh=…)` split cleanly so later phases only add hooks.

---

## Implementation notes

All six phases are implemented. User-facing guides:
[Sessions](sessions.md) and [Always-on runtime](always-on-runtime.md). Tests:
`tests/test_long_lived_context.py` (phase 1), `test_retention.py` (2),
`test_durable_store.py` (3), `test_session.py` (4), `test_runtime.py` (5),
`test_operations.py` (6), plus three examples in `tests/test_examples.py`.

### Where the implementation deviates from the plan, and why

| Plan | Implemented | Why |
|---|---|---|
| `SQLiteGraphStore` on `aiosqlite` behind a `[sqlite]` extra | stdlib `sqlite3` on one dedicated worker thread | no new dependency; the single thread serialises writes in-process, and `BEGIN IMMEDIATE` + WAL handle cross-process |
| Budget breach **pauses** the session; `usd_per_window` | raises `BudgetExceeded(retry_after_s)`; tokens and calls only | pausing inside an agent's tool loop throws away its in-flight messages; prices vary by provider, so cost is left to the caller |
| `Session` acquires a lease | also **reloads the latest checkpoint** when another worker moved the session on | without it, a worker that served a session earlier would run on stale in-memory state |
| Lease loss "does not checkpoint" | cancellation carries `CANCEL_WITHOUT_CHECKPOINT`, which the executor's interrupt handler honours | the Phase 6 interrupt checkpoint would otherwise overwrite the new owner's state |
| Long-term memory via a new navigator path | memory nodes are `origin="runtime"`, `kind="memory"`, scoped by `group_id` | reuses the existing session-scoped runtime-context injection, so the executor needs no change; `prune_session` skips `kind="memory"` |
| Neo4j leases via `MERGE` | Neo4j has no KV support (`NotImplementedError`); the runtime warns and runs without leases | could not be tested here (plan risk 1) |
| CLI loads `--graph configs/...` | daemon serves the graph already in the SQLite file; JSON lines on stdin; `/healthz` | the package has no graph-config loader (see open issues) |
| Escalation "optionally routes to an escalation node" | reassigns the task to `escalation_target`, once, and traces it | `escalation_target` is an assignee, not a node id |
| Viz UI marker for rotated traces (risk 4) | `trace_evicted_count` in the session summary, shown in the UI | loading rotated events back from an exporter is left out |

### Bugs found and fixed along the way

- `checkpoint_context(max_inline_chars=...)` wrote blob references **into the
  live context** (the snapshot shared `outputs` / `state.data` with it), so
  later checkpoints pointed at the first blob. Pruning would then have left
  them dangling.
- `ClaudeCodeExecutor` relied on the old store mutation to get past a
  `pause_before` gate. It now uses the same per-context `consume_pause_before`.
- `NetworkXGraphStore.from_dict` started its own event loop and failed inside a
  running one. It is now purely synchronous, and `save()` / `load()` were added.
- `LLMResponse` carried no token usage. It now has `usage` (Anthropic and
  OpenAI-compatible), and recordings keep it.
- Model ids were hard-coded in four places. They now live in
  `yggdrasil_lm/defaults.py` and can be overridden by environment variable.

### Follow-up fixes

These were open after the first pass and are now fixed:

- `pyproject.toml` `[project.scripts]` pointed `yggdrasil-config` and
  `yggdrasil` at modules that no longer exist, so installing created broken
  commands. Both are gone. `yggdrasil-runtime` (the runtime daemon) replaces
  them, and a test checks that every declared script resolves.
- **Pauses that do no work no longer spend hop budget.** The hop taken by a
  `pause_before` gate or an `ApprovalNode` waiting for a decision is refunded,
  so a gate on the last allowed hop still leaves room for the resumed node.
  A `pause_after` hop did real work and still counts.
- **Resuming a `pause_after` at the paused node continues past it.** The
  node's earlier result is reused (traced as `agent_skip`,
  `reason="resumed_after_pause"`) and it is not executed again. Before, the
  node ran again and paused again, forever. `ClaudeCodeExecutor` ignored
  `pause_after` entirely; it now honours it through the same shared gate.
  Resume records a later fresh `run()` would otherwise inherit are cleared.
- **Intent-inference and history-summary LLM calls spend from the budget.**
  They go through `executor.metered_backend(ctx)`. A spent budget raises
  `BudgetExceeded` on an intent call, as for agent turns. A session skips the
  summary instead, and compacts on a later input, because the run itself
  succeeded. Only `GraphExecutor.route()`, which runs outside any context, is
  unmetered.
