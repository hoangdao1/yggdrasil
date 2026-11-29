# Sessions

A `Session` turns a one-shot `run()` into a conversation that remembers.

```python
from yggdrasil_lm import GraphApp, SQLiteGraphStore

app = GraphApp(store=SQLiteGraphStore("chat.db"))
agent = await app.add_agent("Assistant", system_prompt="You are helpful.")

session = await app.session("user-42", agent)   # restores the latest checkpoint if any
ctx = await session.send("Hi, I'm planning a trip.")
ctx = await session.send("What did I just say?")  # sees the earlier turns
await session.close()                             # final checkpoint
```

Runnable, offline: `python -m examples.chat_session`.

## What a session does

- **Restores state.** `app.session(id, entry)` loads the session's latest
  checkpoint, including history, workflow state, the approval inbox and
  usage. If there is none, it starts fresh.
- **Records the conversation.** After each `send`, the user turn and the
  final assistant text (the last node's output) are appended to
  `session.history`. Every agent in the graph sees that history.
- **Compacts history.** A `HistoryCompactor` keeps history bounded between
  inputs (see below).
- **Checkpoints after every input.** Older checkpoints are pruned to
  `keep_checkpoints` (default 3). Pass `checkpoint=False` to turn this off.
- **Serializes access.** A lock covers the session. An optional `guard`
  (`LeaseManager(...).guard()`) adds a cross-process lease.

## Pauses and approvals

A paused session refuses new input with `SessionPausedError`. It never runs
past a gate.

```python
await session.send("Refund order 42")      # graph pauses at a pause_before node
session.is_paused, session.pending_pause
await session.resume(state_updates={"approval": {"approved": True}})

# ApprovalNode inbox
(task_id,) = session.ctx.state.inbox
await session.approve(task_id, approver="mgr-1")          # or approved=False
```

`resume()` re-enters at the paused node by default. For topological graphs it
re-enters at the session's entry, which skips completed nodes. Pass `entry=`
to override.

## History compaction

| Compactor | LLM call | Behaviour |
|---|---|---|
| `ClipCompactor(max_messages=200)` (default) | no | clips old message bodies and replaces the oldest turns with a marker |
| `SummaryCompactor(max_tokens=4000, keep_recent=6)` | yes | when over budget, folds the oldest turns into one summary message |

Both keep user/assistant alternation intact. The summary call goes through
the executor's backend, so `RecordingBackend` records it and `StubBackend`
replays it.

```python
session = await app.session("user-42", agent, compactor=SummaryCompactor(max_tokens=8000))
```

## Long-term memory

```python
await session.remember("The user prefers email over phone.")
await session.memories()   # ["The user prefers email over phone."]
```

A memory is a `ContextNode` scoped to the session (`group_id=session_id`,
`origin="runtime"`, `kind="memory"`). The `ContextNavigator` injects it into
that session's agents automatically and never into another session's. Agents
can write memories themselves with the `tools.memory.remember` tool (registered
by `app.use_default_tools()`). Nothing is extracted automatically, so every
memory comes from a deliberate write. `prune_session` keeps memories.

## Related docs

- [Always-on runtime](always-on-runtime.md): many sessions, workers, scheduling
- [Long-running workflows](long-running-workflows.md)
