"""AgentRuntime — the always-on loop around sessions.

One ``AgentRuntime`` per worker process::

    runtime = AgentRuntime(app, entry=agent, worker_id="w1")
    async with runtime:                       # starts the scheduler tick
        ctx = await runtime.ask("user-42", "hello")

What it adds on top of :class:`Session`:

- **Ingress queue per session** — inputs for one session run strictly in order,
  so a message that arrives mid-run waits instead of racing on the context.
  Back-pressure via ``max_queue_per_session`` / ``max_sessions``
  (:class:`RuntimeOverloaded`).
- **Leases** — each operation holds the session's lease, so two workers on one
  durable store never run the same session at once; a session another worker
  moved on is reloaded from its latest checkpoint first.
- **Scheduler** — durable one-shot and cron inputs, and approval escalation,
  fired through the same queues (so they respect ordering and leases).
- **Lifecycle** — idle sessions are checkpointed and evicted; ``stop()`` drains
  in-flight work within a grace period, cancels the rest, flushes event hooks,
  and releases leases. ``health()`` reports liveness and load.
- **Runtime-wide budget** — a token/call ceiling across all sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, Self

from yggdrasil_lm.core.budget import Budget, UsageLedger, usage_tokens
from yggdrasil_lm.core.executor import ExecutionContext, GraphExecutor, QueryContent
from yggdrasil_lm.runtime.leases import LeaseManager
from yggdrasil_lm.runtime.scheduler import Scheduler
from yggdrasil_lm.runtime.session import Session

_log = logging.getLogger(__name__)

Operation = Callable[[Session], Awaitable[Any]]


class RuntimeOverloaded(RuntimeError):
    """A queue or the session cap is full; retry later."""


class RuntimeStopped(RuntimeError):
    """The runtime is not accepting work."""


@dataclass(frozen=True)
class RuntimeLimits:
    max_queue_per_session: int = 100
    max_sessions: int = 1000
    max_concurrent_runs: int = 32
    idle_session_s: float = 300.0
    lease_ttl_s: float = 30.0
    tick_s: float = 1.0
    shutdown_grace_s: float = 30.0


@dataclass
class InboundMessage:
    session_id: str
    query: QueryContent
    state: dict[str, Any] | None = None


class IngressSource(Protocol):
    """Anything that yields inbound messages (HTTP handler, queue consumer, …)."""

    def __aiter__(self) -> AsyncIterator[InboundMessage]: ...


class MemoryIngress:
    """In-process ingress source — ``await source.put(msg)``; ``close()`` ends it."""

    _DONE = object()

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()

    async def put(self, message: InboundMessage) -> None:
        await self._queue.put(message)

    async def close(self) -> None:
        await self._queue.put(self._DONE)

    async def __aiter__(self) -> AsyncIterator[InboundMessage]:
        while (item := await self._queue.get()) is not self._DONE:
            yield item


@dataclass
class _Job:
    op: Operation
    future: asyncio.Future[Any]


@dataclass
class _Worker:
    session_id: str
    queue: asyncio.Queue[_Job]
    task: asyncio.Task[None] | None = None
    session: Session | None = None
    busy: bool = False
    last_active: float = field(default_factory=time.monotonic)


class AgentRuntime:
    """Serve many sessions of one agent graph, durably and in order."""

    def __init__(
        self,
        app_or_executor: Any,
        *,
        entry: Any,
        worker_id: str | None = None,
        limits: RuntimeLimits | None = None,
        budget: Budget | None = None,
        leases: bool | None = None,
        session_kwargs: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.executor: GraphExecutor = getattr(app_or_executor, "executor", app_or_executor)
        self.entry_node_id: str = getattr(entry, "node_id", entry)
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.limits = limits or RuntimeLimits()
        self.budget = budget
        self.session_kwargs = dict(session_kwargs or {})
        self.clock = clock
        self.leases = LeaseManager(
            self.executor.store, self.worker_id, ttl_s=self.limits.lease_ttl_s, clock=clock,
        )
        self._use_leases = leases
        self.scheduler = Scheduler(self.executor.store, clock=clock)
        self._workers: dict[str, _Worker] = {}
        self._run_slots = asyncio.Semaphore(self.limits.max_concurrent_runs)
        self._ledger = UsageLedger()
        self._background: set[asyncio.Task[Any]] = set()
        self._tick_task: asyncio.Task[None] | None = None
        self.accepting = False
        self.started_at: float | None = None
        self.executor.usage_listeners.append(self._on_usage)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, *, tick: bool = True) -> None:
        if self._use_leases is None:
            self._use_leases = await self._store_supports_kv()
        self.accepting = True
        self.started_at = self.clock()
        if tick:
            self._tick_task = asyncio.ensure_future(self._tick_forever())

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    def install_signal_handlers(self) -> None:
        """Stop gracefully on SIGTERM / SIGINT (call from inside the running loop)."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: self._spawn(self.stop()))

    async def stop(self) -> None:
        """Drain in-flight work (up to the grace period), then shut down cleanly."""
        if not self.accepting and self.started_at is None:
            return
        self.accepting = False
        await self._cancel(self._tick_task)
        for task in list(self._background):
            await self._cancel(task)
        workers = [w.task for w in self._workers.values() if w.task is not None]
        for w in self._workers.values():
            w.queue.put_nowait(_Job(_stop_sentinel, asyncio.get_running_loop().create_future()))
        if workers:
            _done, pending = await asyncio.wait(workers, timeout=self.limits.shutdown_grace_s)
            for task in pending:
                await self._cancel(task)
        await self.executor.drain_hooks(timeout=self.limits.shutdown_grace_s)
        await self.leases.release_all()
        self._workers.clear()
        self.started_at = None

    # ------------------------------------------------------------------
    # Submitting work
    # ------------------------------------------------------------------

    async def submit(
        self, session_id: str, query: QueryContent, *, state: dict[str, Any] | None = None,
    ) -> asyncio.Future[ExecutionContext]:
        """Queue an input for ``session_id``; the future resolves to its context."""
        return self._enqueue(session_id, _send_op(query, state))

    async def ask(
        self, session_id: str, query: QueryContent, *, state: dict[str, Any] | None = None,
    ) -> ExecutionContext:
        """Submit and wait for the result."""
        result: ExecutionContext = await await_future(await self.submit(session_id, query, state=state))
        return result

    async def resume(self, session_id: str, **kwargs: Any) -> ExecutionContext:
        result: ExecutionContext = await await_future(
            self._enqueue(session_id, lambda s: s.resume(**kwargs)),
        )
        return result

    async def approve(self, session_id: str, task_id: str, **kwargs: Any) -> ExecutionContext:
        result: ExecutionContext = await await_future(
            self._enqueue(session_id, lambda s: s.approve(task_id, **kwargs)),
        )
        return result

    async def call(self, session_id: str, op: Operation) -> Any:
        """Run an arbitrary operation on the session, in its queue, under its lease."""
        return await await_future(self._enqueue(session_id, op))

    def attach(self, source: IngressSource) -> asyncio.Task[Any]:
        """Consume an ingress source in the background, submitting each message."""
        async def pump() -> None:
            async for message in source:
                fut = await self.submit(message.session_id, message.query, state=message.state)
                fut.add_done_callback(_log_job_failure)
        return self._spawn(pump())

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    async def schedule(self, session_id: str, query: Any, *, at: datetime) -> str:
        return await self.scheduler.once(session_id, query, at=at)

    async def every(self, session_id: str, query: Any, *, cron: str) -> str:
        return await self.scheduler.every(session_id, query, cron=cron)

    async def tick(self) -> int:
        """Fire due schedules and escalate overdue approvals; returns jobs queued."""
        queued = 0
        for entry in await self.scheduler.claim_due():
            fut = self._enqueue(entry["session_id"], _send_op(entry["query"], entry.get("state")))
            fut.add_done_callback(_log_job_failure)
            queued += 1
        for session_id in await self.scheduler.claim_overdue_approvals():
            now = datetime.fromtimestamp(self.clock(), UTC)
            fut = self._enqueue(session_id, _escalate_op(now))
            fut.add_done_callback(_log_job_failure)
            queued += 1
        return queued

    async def _tick_forever(self) -> None:
        while True:
            try:
                await self.tick()
                await self._evict_idle()
            except Exception:  # noqa: BLE001 — the loop must survive a bad tick
                _log.warning("runtime tick failed", exc_info=True)
            await asyncio.sleep(self.limits.tick_s)

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        oldest_pause = min(
            (w.session.ctx.trace[-1].timestamp.timestamp()
             for w in self._workers.values()
             if w.session is not None and w.session.is_paused and w.session.ctx.trace),
            default=None,
        )
        return {
            "live": True,
            "ready": self.accepting,
            "worker_id": self.worker_id,
            "uptime_s": 0.0 if self.started_at is None else self.clock() - self.started_at,
            "active_sessions": len(self._workers),
            "busy_sessions": sum(w.busy for w in self._workers.values()),
            "queue_depth": sum(w.queue.qsize() for w in self._workers.values()),
            "leases_held": len(self.leases.held),
            "oldest_pause_age_s": None if oldest_pause is None else self.clock() - oldest_pause,
            "window_tokens": int(sum(e[1] for e in self._ledger.entries)),
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _enqueue(self, session_id: str, op: Operation) -> asyncio.Future[Any]:
        if not self.accepting:
            raise RuntimeStopped("runtime is not running (call start())")
        worker = self._workers.get(session_id)
        if worker is None:
            if len(self._workers) >= self.limits.max_sessions:
                raise RuntimeOverloaded(f"session cap {self.limits.max_sessions} reached")
            worker = _Worker(session_id, asyncio.Queue(self.limits.max_queue_per_session))
            self._workers[session_id] = worker
            worker.task = asyncio.ensure_future(self._work(worker))
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        try:
            worker.queue.put_nowait(_Job(op, future))
        except asyncio.QueueFull:
            raise RuntimeOverloaded(f"queue for {session_id!r} is full") from None
        return future

    async def _work(self, worker: _Worker) -> None:
        try:
            while True:
                job = await worker.queue.get()
                if job.op is _stop_sentinel:
                    break
                await self._run_job(worker, job)
        finally:
            await self._close_session(worker)

    async def _run_job(self, worker: _Worker, job: _Job) -> None:
        worker.busy = True
        try:
            async with self._run_slots:
                self._check_runtime_budget()
                session = await self._session_for(worker)
                result = await job.op(session)
                await self._track_approval_deadline(session)
            if not job.future.done():
                job.future.set_result(result)
        except asyncio.CancelledError:
            if not job.future.done():
                job.future.cancel()
            raise
        except Exception as exc:  # noqa: BLE001 — delivered to the submitter
            if not job.future.done():
                job.future.set_exception(exc)
        finally:
            worker.busy = False
            worker.last_active = time.monotonic()

    async def _session_for(self, worker: _Worker) -> Session:
        if worker.session is None:
            kwargs = dict(self.session_kwargs)
            if self._use_leases:
                kwargs.setdefault("guard", self.leases.guard())
            worker.session = await Session.open(
                self.executor, worker.session_id, self.entry_node_id, **kwargs,
            )
        return worker.session

    async def _track_approval_deadline(self, session: Session) -> None:
        if not self._use_leases:   # needs the kv table — same capability as leases
            return
        await self.scheduler.track_approval_due(session.session_id, session.earliest_approval_due())

    async def _close_session(self, worker: _Worker) -> None:
        if worker.session is not None and not worker.session.closed:
            with contextlib.suppress(Exception):
                await worker.session.close()

    async def _evict_idle(self) -> None:
        cutoff = time.monotonic() - self.limits.idle_session_s
        idle = [
            w for w in self._workers.values()
            if not w.busy and w.queue.empty() and w.last_active < cutoff
        ]
        for worker in idle:
            self._workers.pop(worker.session_id, None)
            worker.queue.put_nowait(
                _Job(_stop_sentinel, asyncio.get_running_loop().create_future()),
            )

    def _on_usage(self, _ctx: ExecutionContext, usage: dict[str, int]) -> None:
        self._ledger.add(usage_tokens(usage), self.clock())

    def _check_runtime_budget(self) -> None:
        if self.budget is not None:
            self._ledger.check(self.budget, self.clock())

    async def _store_supports_kv(self) -> bool:
        try:
            await self.executor.store.kv_get("__ygg_probe__")
        except NotImplementedError:
            _log.warning("store has no key-value support: leases and durable schedules are off")
            return False
        return True

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    @staticmethod
    async def _cancel(task: asyncio.Task[Any] | None) -> None:
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


def _send_op(query: QueryContent, state: dict[str, Any] | None) -> Operation:
    async def op(session: Session) -> ExecutionContext:
        return await session.send(query, state=state)
    return op


def _escalate_op(now: datetime) -> Operation:
    async def op(session: Session) -> list[str]:
        return await session.escalate_overdue(now)
    return op


async def _stop_sentinel(_session: Session) -> None:
    """Queue marker that tells a session worker to close and exit."""


async def await_future(future: asyncio.Future[Any]) -> Any:
    return await future


def _log_job_failure(future: asyncio.Future[Any]) -> None:
    if not future.cancelled() and future.exception() is not None:
        _log.warning("background runtime job failed", exc_info=future.exception())
