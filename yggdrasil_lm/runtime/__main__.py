"""Minimal standalone daemon over a durable store.

    python -m yggdrasil_lm.runtime --store ygg.db --entry <agent-node-id> [--health-port 8081]

Reads JSON lines on stdin — ``{"session_id": "...", "query": "..."}`` — and writes
one JSON line per result to stdout: ``{"session_id", "text", "paused"}`` or
``{"session_id", "error"}``. The graph is whatever already lives in the SQLite
store (build it once with ``GraphApp(store=SQLiteGraphStore(path))``).

``--health-port`` serves ``GET /healthz`` with ``runtime.health()`` as JSON.
SIGTERM / SIGINT drain in-flight work before exiting.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from typing import Any

from yggdrasil_lm.app import GraphApp
from yggdrasil_lm.backends.sqlite import SQLiteGraphStore
from yggdrasil_lm.runtime.runtime import AgentRuntime
from yggdrasil_lm.runtime.session import final_text


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m yggdrasil_lm.runtime", description=__doc__)
    p.add_argument("--store", required=True, help="SQLite file holding the graph")
    p.add_argument("--entry", required=True, help="entry node id")
    p.add_argument("--provider", default=None, help="anthropic | compatible | claude-code")
    p.add_argument("--worker-id", default=None)
    p.add_argument("--health-port", type=int, default=None)
    return p


async def _stdin_lines() -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    while line := await loop.run_in_executor(None, sys.stdin.readline):
        yield line


def _emit(line: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(line, default=str) + "\n")
    sys.stdout.flush()


async def serve_lines(
    runtime: AgentRuntime,
    lines: AsyncIterator[str],
    emit: Callable[[dict[str, Any]], None] = _emit,
) -> None:
    """Submit each JSON line; emit each result as it completes (per-session order kept)."""
    pending: set[asyncio.Task[None]] = set()

    async def handle(session_id: str, query: Any) -> None:
        try:
            ctx = await runtime.ask(session_id, query)
            emit({"session_id": session_id, "text": final_text(ctx), "paused": ctx.is_paused()})
        except Exception as exc:  # noqa: BLE001 — reported to the caller line by line
            emit({"session_id": session_id, "error": f"{type(exc).__name__}: {exc}"})

    async for raw in lines:
        if not raw.strip():
            continue
        try:
            msg = json.loads(raw)
            task = asyncio.ensure_future(handle(str(msg["session_id"]), msg["query"]))
        except (ValueError, KeyError, TypeError) as exc:
            emit({"error": f"bad input line: {exc}"})
            continue
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending)


async def serve_health(runtime: AgentRuntime, port: int) -> asyncio.Server:
    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readline()
        ok = request.startswith(b"GET /healthz")
        body = json.dumps(runtime.health() if ok else {"error": "not found"}).encode()
        status = b"200 OK" if ok else b"404 Not Found"
        writer.write(
            b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode() + body,
        )
        await writer.drain()
        writer.close()
    return await asyncio.start_server(respond, "127.0.0.1", port)


async def main_async(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    store = SQLiteGraphStore(args.store)
    app = GraphApp(store=store, provider=args.provider)
    app.use_default_tools()
    runtime = AgentRuntime(app, entry=args.entry, worker_id=args.worker_id)
    await runtime.start()
    runtime.install_signal_handlers()
    server = await serve_health(runtime, args.health_port) if args.health_port else None
    try:
        await serve_lines(runtime, _stdin_lines())
    finally:
        if server is not None:
            server.close()
        await runtime.stop()
        await store.close()


def main(argv: list[str] | None = None) -> None:
    asyncio.run(main_async(argv))


if __name__ == "__main__":
    main()
