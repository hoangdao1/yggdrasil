# Choose a Backend

`yggdrasil` separates orchestration from model providers.

## Fast Rule Of Thumb

- Use `provider="anthropic"` if you want the default hosted path
- Use `provider="claude-code"` if you want local Claude Code sub-agents authenticated
  through your Claude Code CLI session
- Use `provider="compatible"` for OpenAI-compatible APIs, including OpenAI itself
- Pass `backend=...` directly when you need full control

## Builder API

Anthropic:

```python
from yggdrasil_lm import GraphApp

app = GraphApp(provider="anthropic", api_key="sk-ant-...")
```

Compatible hosted API:

```python
from yggdrasil_lm import GraphApp

app = GraphApp(
    provider="compatible",
    api_key="sk-...",
)
```

Local compatible server:

```python
from yggdrasil_lm import GraphApp

app = GraphApp(
    provider="compatible",
    # `provider="openai"` still works as a compatibility alias.
    base_url="http://localhost:11434/v1",
    api_key="ollama",
)
```

Claude Code executor:

```python
from yggdrasil_lm import GraphApp

app = GraphApp(
    provider="claude-code",
    cwd="/path/to/project",
    permission_mode="acceptEdits",
)
```

This path uses `ClaudeCodeExecutor`: each `AgentNode` runs as a Claude Code
sub-agent, and graph `ToolNode`s can be bridged into the sub-agent as in-process
MCP tools. It does not require `ANTHROPIC_API_KEY` just to construct the
executor; routing uses the local `claude` CLI when available.

## Low-Level API

```python
from yggdrasil_lm import ClaudeCodeExecutor, GraphExecutor, OpenAIBackend

executor = GraphExecutor(
    store,
    backend=OpenAIBackend(base_url="http://localhost:11434/v1", api_key="ollama"),
)

claude_code_executor = ClaudeCodeExecutor(store, cwd="/path/to/project")
```

## Graph Stores

| Store | Durable | Multi-process | Use for |
|---|---|---|---|
| `NetworkXGraphStore` | no (`save`/`load` to JSON) | no | tests, notebooks, single short-lived runs |
| `SQLiteGraphStore("ygg.db")` | yes, one file | yes (WAL + atomic compare-and-set) | always-on agents, sessions, leases, schedules |
| `Neo4jGraphStore` | yes | yes | large shared knowledge graphs (no leases yet) |

```python
from yggdrasil_lm import GraphApp, SQLiteGraphStore

app = GraphApp(store=SQLiteGraphStore("ygg.db"))   # stdlib sqlite3, no extra install
```

`SQLiteGraphStore` keeps nodes, edges, checkpoints (indexed for
`latest_checkpoint(session_id)`), and the key-value table used by leases and
schedules. See [Always-on runtime](always-on-runtime.md).

## Why This Split Exists

The runtime should not force a single model provider. The builder API is there to make setup discoverable, while the low-level backend classes still expose full control.
