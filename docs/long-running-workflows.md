# Long-Running Workflows

Yggdrasil includes runtime helpers for workflows that must pause, survive restarts, and resume later.

These features build on top of normal graph execution. You still model the workflow as graph nodes and edges, but the runtime can persist operational state around that graph.

Use this when:

- a human approval happens later
- an external callback arrives minutes or hours afterward
- a worker process may restart between steps
- multiple workers need coarse coordination over resumptions

## Core Building Blocks

The long-running workflow model has two main parts:

1. Pause and resume
2. Checkpoints

### Pause And Resume

A workflow can pause because of:

- `pause_before=True`
- `pause_after=True`
- `wait_for_input="..."`
- an `ApprovalNode`
- deterministic routing rules that pause on match

Resume with the same `ExecutionContext` after updating workflow state:

```python
ctx = await executor.run(approval.node_id, "Review this request.")

ctx.state.data["approval"] = {"approved": True, "approver": "mgr-1"}
resumed = await executor.resume(approval.node_id, ctx, query="Continue.")
```

When a paused workflow resumes, the trace records a `resume` event and execution continues with the preserved workflow state.

Resuming at the paused node does the following:

- `pause_before`: the node runs. Its gate is passed once for this resume.
- `pause_after`: the node is **not** run again. Its earlier result is reused,
  traced as `agent_skip`, and execution continues to the next node.
- `ApprovalNode`: the node reads the decision from `state.data[input_key]`
  and routes on it.

A pause taken before the node does any work (`pause_before`, an approval
wait) does not count against `max_hops`. A resume continues the paused run's
hop budget and does not start a new one.

### Checkpoints

Use checkpoints when the process that paused the run might not be the process that resumes it.

```python
checkpoint = await executor.checkpoint_context(ctx)
restored = await executor.load_checkpoint(checkpoint.node_id)
resumed = await executor.resume(entry.node_id, restored, query="Continue.")
```

Or in one step:

```python
resumed = await executor.resume_from_checkpoint(
    checkpoint.node_id,
    entry.node_id,
    query="Continue.",
)
```

Checkpoint nodes store a serialized `ExecutionContext`.

### Reusing A Context

A context can serve many inputs. `max_hops` applies to **each run**: `run()`
resets `ctx.run_hops`, while `resume()` continues the paused run's budget.
`ctx.hop_count` is the lifetime total. Resuming a `pause_before` gate lets that
context pass it once. The gate is never removed from the shared graph, so other
sessions still pause there.

### Auto-Checkpointing And Restarts

```python
from yggdrasil_lm import ExecutionOptions, SQLiteGraphStore

executor = GraphExecutor(SQLiteGraphStore("ygg.db"), backend=backend)
executor.default_auto_checkpoint = "pause"        # "pause" | "run_end" | "both"
ctx = await executor.run(entry.node_id, "...")    # or options=ExecutionOptions(auto_checkpoint=...)

# ...later, in another process:
restored = await executor.load_latest_checkpoint(ctx.session_id)
```

A cancelled run (shutdown, SIGTERM) is marked `interrupted` and, with
auto-checkpointing on, checkpointed so another process can resume it.
`RetentionPolicy(checkpoints_per_session=K)` prunes older checkpoints.
Checkpoints written for an older `graph_version` are migrated on load (see
[Always-on runtime](always-on-runtime.md#graph-version-migrations)).

Runnable, offline: `python -m examples.durable_restart`.

## Trace And Debugging

Long-running workflows emit richer trace events than a simple request-response run.

Watch for:

- `pause`
- `resume`
- `checkpoint`
- `approval_task`

Use:

- `inspect_trace(ctx)` for terminal inspection
- `serve_trace(ctx, store=executor.store)` for the browser UI
- `explain_run(ctx)` for a structured summary

## Choosing The Right Level

Use the simplest thing that fits:

- use `resume(...)` if the same process keeps the context in memory
- add checkpoints when resumptions may happen later or elsewhere
- use a [`Session`](sessions.md) for a conversation that keeps history across inputs
- use the [`AgentRuntime`](always-on-runtime.md) for many sessions, several workers, and schedules

## Related Docs

- [Workflow patterns](workflow-patterns.md)
- [Observability](observability.md)
- [API reference](../API_REFERENCE.md)
