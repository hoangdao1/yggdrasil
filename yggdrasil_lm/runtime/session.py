"""A long-lived conversation with one agent graph.

``Session`` owns one :class:`ExecutionContext` per ``session_id`` and turns the
executor's one-shot ``run()`` into a conversation:

- the context (history, workflow state, inbox) is restored from the session's
  latest checkpoint, so a restart picks up where it left off
- each :meth:`send` appends the user / assistant turns to the history and
  compacts it with a :class:`HistoryCompactor`
- a checkpoint is written after every input (older ones are pruned)
- access is serialised with a lock, and optionally guarded by a cross-process
  lease (see :mod:`yggdrasil_lm.runtime.leases`)

A paused session refuses new input (:class:`SessionPausedError`) until it is
resumed or its approval is decided — it never silently runs past a gate.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from yggdrasil_lm.core.budget import BudgetExceeded
from yggdrasil_lm.core.executor import (
    ApprovalTask,
    ExecutionContext,
    GraphExecutor,
    QueryContent,
    WorkflowPause,
    _text_of,
)
from yggdrasil_lm.core.history import ClipCompactor, HistoryCompactor
from yggdrasil_lm.core.retention import CHECKPOINT_SEQ_KEY, RetentionPolicy
from yggdrasil_lm.runtime.leases import Lease, LeaseLost
from yggdrasil_lm.tools.memory import list_memories, write_memory

SessionGuard = Callable[[str], AbstractAsyncContextManager[Any]]

_AWAITING_REPLY_KEY = "_session_awaiting_reply"
DEFAULT_KEEP_CHECKPOINTS = 3


class SessionPausedError(RuntimeError):
    """Raised by :meth:`Session.send` while the session waits at a pause."""

    def __init__(self, pause: WorkflowPause | None) -> None:
        self.pause = pause
        detail = f" at {pause.node_name or pause.node_id} ({pause.reason})" if pause else ""
        super().__init__(f"session is paused{detail}; resume or approve it first")


def final_text(ctx: ExecutionContext) -> str:
    """The text the run ended on (the last node's output)."""
    return _text_of(ctx.state.data.get("_last_output"))


@contextlib.asynccontextmanager
async def _no_guard(_session_id: str) -> AsyncIterator[None]:
    yield None


class Session:
    """One conversation: ``await session.send("...")`` → ExecutionContext."""

    def __init__(
        self,
        executor: GraphExecutor,
        ctx: ExecutionContext,
        entry_node_id: str,
        *,
        strategy: str = "sequential",
        compactor: HistoryCompactor | None = None,
        checkpoint: bool = True,
        guard: SessionGuard | None = None,
        max_hops: int = 20,
    ) -> None:
        self.executor = executor
        self.ctx = ctx
        self.entry_node_id = entry_node_id
        self.strategy = strategy
        self.compactor: HistoryCompactor = compactor or ClipCompactor()
        self.checkpoint_each_input = checkpoint
        self.guard: SessionGuard = guard or _no_guard
        self.max_hops = max_hops
        self._lock = asyncio.Lock()
        self._stale = False
        self.closed = False

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    async def open(
        cls,
        executor: GraphExecutor,
        session_id: str,
        entry_node_id: str,
        *,
        keep_checkpoints: int | None = DEFAULT_KEEP_CHECKPOINTS,
        **kwargs: Any,
    ) -> Session:
        """Restore ``session_id`` from its latest checkpoint, or start it fresh."""
        ctx = await executor.load_latest_checkpoint(session_id)
        if ctx is None:
            ctx = ExecutionContext(
                query="",
                session_id=session_id,
                retention=executor.default_retention or RetentionPolicy(),
            )
        if keep_checkpoints is not None and ctx.retention.checkpoints_per_session is None:
            ctx.retention = replace(ctx.retention, checkpoints_per_session=keep_checkpoints)
        return cls(executor, ctx, entry_node_id, **kwargs)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def session_id(self) -> str:
        return self.ctx.session_id

    @property
    def history(self) -> list[dict[str, Any]]:
        return self.ctx.extra_messages

    @property
    def is_paused(self) -> bool:
        return self.ctx.is_paused()

    @property
    def pending_pause(self) -> WorkflowPause | None:
        return self.ctx.state.pending_pause

    # ------------------------------------------------------------------
    # Conversation
    # ------------------------------------------------------------------

    async def send(
        self, query: QueryContent, *, state: dict[str, Any] | None = None,
    ) -> ExecutionContext:
        """Run one user input through the graph and record the exchange."""
        async with self._exclusive():
            if self.ctx.is_paused():
                raise SessionPausedError(self.ctx.state.pending_pause)
            await self.executor.run(
                self.entry_node_id, query,
                strategy=self.strategy, max_hops=self.max_hops,
                execution_context=self.ctx, state=state,
            )
            self.ctx.extra_messages.append({"role": "user", "content": query})
            await self._after_run()
            return self.ctx

    async def resume(
        self,
        *,
        state_updates: dict[str, Any] | None = None,
        query: QueryContent | None = None,
        entry: str | None = None,
    ) -> ExecutionContext:
        """Continue a paused session (an external callback arrived, a human decided).

        ``entry`` defaults to the paused node for sequential/parallel graphs and
        to the session's entry for topological ones (completed nodes are skipped).
        """
        async with self._exclusive():
            pause = self.ctx.state.pending_pause
            if not self.ctx.is_paused() or pause is None:
                raise ValueError("session is not paused")
            if state_updates:
                self.ctx.state.data.update(state_updates)
            default_entry = self.entry_node_id if self.strategy == "topological" else pause.node_id
            await self.executor.resume(
                entry or default_entry, self.ctx, query=query, strategy=self.strategy,
            )
            await self._after_run()
            return self.ctx

    async def approve(
        self,
        task_id: str,
        *,
        approved: bool = True,
        approver: str | None = None,
    ) -> ExecutionContext:
        """Decide a pending ApprovalTask from the inbox and resume."""
        task = self.ctx.state.inbox.get(task_id)
        if task is None or task.status != "pending":
            raise KeyError(f"no pending approval task {task_id!r}")
        input_key = str(task.metadata.get("input_key", "approval"))
        decision = {"approved": approved, "assigned_to": approver or task.assigned_to}
        return await self.resume(state_updates={input_key: decision}, entry=task.node_id)

    def _overdue_candidates(self) -> list[ApprovalTask]:
        return [
            t for t in self.ctx.state.inbox.values()
            if t.status == "pending" and t.due_at is not None
            and not t.metadata.get("escalated_at")
        ]

    def earliest_approval_due(self) -> datetime | None:
        """Deadline of the next pending, not-yet-escalated approval task."""
        due = [t.due_at for t in self._overdue_candidates() if t.due_at is not None]
        return min(due) if due else None

    async def escalate_overdue(self, now: datetime | None = None) -> list[str]:
        """Escalate every pending approval past its ``due_at``; returns task ids.

        The task is reassigned to its ``escalation_target`` (when set) and marked,
        so it escalates once. The session stays paused — escalation changes who
        must decide, not the decision.
        """
        async with self._exclusive():
            current = now or datetime.now(UTC)
            overdue = [
                t for t in self._overdue_candidates()
                if t.due_at is not None and t.due_at <= current
            ]
            for task in overdue:
                self._escalate(task, current)
            if overdue and self.checkpoint_each_input:
                await self.checkpoint()
            return [t.task_id for t in overdue]

    def _escalate(self, task: ApprovalTask, now: datetime) -> None:
        task.assigned_to = task.escalation_target or task.assigned_to
        task.metadata["escalated_at"] = now.isoformat()
        payload = {
            "action": "escalated", "task_id": task.task_id,
            "assigned_to": task.assigned_to,
            "due_at": task.due_at.isoformat() if task.due_at else None,
        }
        self.executor._emit(self.ctx, "schedule", task.node_id, "", payload={**payload, "action": "fired"})
        self.executor._emit(self.ctx, "approval_task", task.node_id, "", payload=payload)

    # ------------------------------------------------------------------
    # Memory
    # ------------------------------------------------------------------

    async def remember(self, fact: str, *, tags: list[str] | None = None) -> str:
        """Store a long-term memory for this session; returns its node id."""
        node = await write_memory(self.executor.store, self.session_id, fact, tags=tags)
        return node.node_id

    async def memories(self) -> list[str]:
        return [n.content for n in await list_memories(self.executor.store, self.session_id)]

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def checkpoint(self) -> str:
        node = await self.executor.checkpoint_context(self.ctx, name="Session checkpoint")
        return node.node_id

    async def close(self) -> None:
        """Write a final checkpoint (when enabled). Further use is an error."""
        if self.closed:
            return
        async with self._exclusive():
            if self.checkpoint_each_input:
                await self.checkpoint()
            self.closed = True

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        if self.closed:
            raise RuntimeError(f"session {self.session_id!r} is closed")
        async with self._lock:
            try:
                async with self.guard(self.session_id) as lease:
                    if lease is not None:
                        await self._refresh_if_stale()
                        self._emit_lease(lease)
                    yield
            except LeaseLost:
                self._stale = True       # in-memory ctx is half-run: reload next time
                raise

    async def _refresh_if_stale(self) -> None:
        """Reload from the store when another worker checkpointed this session since.

        Only meaningful under a lease: between our operations another worker may
        have owned the session and moved it on.
        """
        latest = await self.executor.store.latest_checkpoint(self.session_id)
        if latest is None:
            return
        ours = self.ctx.state.metadata.get(CHECKPOINT_SEQ_KEY)
        if self._stale or latest.attributes.get("seq") != ours:
            self.ctx = await self.executor.load_checkpoint(latest.node_id)
            self._stale = False

    def _emit_lease(self, lease: Lease) -> None:
        self.executor._emit(
            self.ctx, "lease", self.entry_node_id, "",
            payload={"action": "acquired", "owner": lease.owner, "expires_at": lease.expires_at},
        )

    async def _after_run(self) -> None:
        meta = self.ctx.state.metadata
        if self.ctx.is_paused():
            meta[_AWAITING_REPLY_KEY] = True
        else:
            meta.pop(_AWAITING_REPLY_KEY, None)
            self.ctx.extra_messages.append(
                {"role": "assistant", "content": final_text(self.ctx)},
            )
        # A summary call spends from the session's budget. When the budget is spent,
        # history is left as is and compacted on a later input; the run succeeded.
        with contextlib.suppress(BudgetExceeded):
            self.ctx.extra_messages[:] = await self.compactor.compact(
                self.ctx.extra_messages, backend=self.executor.metered_backend(self.ctx),
            )
        if self.checkpoint_each_input:
            await self.checkpoint()
