"""Session leases: at most one worker runs a given session at a time.

A lease is a small JSON record in the store's key-value table —
``{"owner", "token", "expires_at"}`` — taken and renewed with
``GraphStore.compare_and_set``, so it is safe across processes for stores that
offer an atomic compare-and-set (``SQLiteGraphStore``; ``NetworkXGraphStore``
within one process). Stores without it raise ``NotImplementedError``.

While a worker holds a lease a heartbeat renews it every ``ttl / 3`` seconds.
If a renewal fails — another worker took over after a stall — the guarded task
is cancelled and :class:`LeaseLost` is raised, so the stale worker stops before
it can write a checkpoint over the new owner's state.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from yggdrasil_lm.core.executor import CANCEL_WITHOUT_CHECKPOINT
from yggdrasil_lm.core.store import GraphStore

LEASE_PREFIX = "lease:"
_HEARTBEATS_PER_TTL = 3


class LeaseHeld(RuntimeError):
    """Another live worker holds the session's lease."""

    def __init__(self, session_id: str, owner: str | None) -> None:
        self.session_id = session_id
        self.owner = owner
        super().__init__(f"session {session_id!r} is leased by {owner!r}")


class LeaseLost(RuntimeError):
    """The lease expired or was taken over while work was in flight."""


@dataclass(frozen=True)
class Lease:
    session_id: str
    owner: str
    token: str
    expires_at: float

    def record(self) -> dict[str, Any]:
        return {"owner": self.owner, "token": self.token, "expires_at": self.expires_at}


class LeaseManager:
    """Acquire / renew / release session leases for one worker (``owner``)."""

    def __init__(
        self,
        store: GraphStore,
        owner: str | None = None,
        *,
        ttl_s: float = 30.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.owner = owner or f"worker-{uuid.uuid4().hex[:8]}"
        self.ttl_s = ttl_s
        self.clock = clock
        self.held: dict[str, Lease] = {}

    @staticmethod
    def key(session_id: str) -> str:
        return LEASE_PREFIX + session_id

    async def holder(self, session_id: str) -> dict[str, Any] | None:
        """The live lease record, or None when the session is free."""
        current = await self.store.kv_get(self.key(session_id))
        if current is None or float(current.get("expires_at", 0)) <= self.clock():
            return None
        record: dict[str, Any] = current
        return record

    async def acquire(self, session_id: str) -> Lease | None:
        """Take the lease if it is free, expired, or already ours; None otherwise."""
        key = self.key(session_id)
        current = await self.store.kv_get(key)
        now = self.clock()
        if (current is not None and current.get("owner") != self.owner
                and float(current.get("expires_at", 0)) > now):
            return None
        lease = Lease(session_id, self.owner, uuid.uuid4().hex, now + self.ttl_s)
        if not await self.store.compare_and_set(key, current, lease.record()):
            return None
        self.held[session_id] = lease
        return lease

    async def renew(self, lease: Lease) -> Lease | None:
        """Extend a lease we still hold; None when it was lost."""
        key = self.key(lease.session_id)
        renewed = Lease(lease.session_id, lease.owner, lease.token, self.clock() + self.ttl_s)
        if not await self.store.compare_and_set(key, lease.record(), renewed.record()):
            self.held.pop(lease.session_id, None)
            return None
        self.held[lease.session_id] = renewed
        return renewed

    async def release(self, lease: Lease) -> None:
        """Give the lease up (no-op when it already moved on)."""
        current = self.held.pop(lease.session_id, lease)
        await self.store.compare_and_set(self.key(lease.session_id), current.record(), None)

    async def release_all(self) -> None:
        for lease in list(self.held.values()):
            await self.release(lease)

    @contextlib.asynccontextmanager
    async def hold(self, session_id: str) -> AsyncIterator[Lease]:
        """Hold the lease for the block, with a heartbeat; raise LeaseHeld / LeaseLost."""
        lease = await self.acquire(session_id)
        if lease is None:
            current = await self.holder(session_id)
            raise LeaseHeld(session_id, current.get("owner") if current else None)
        lost = asyncio.Event()
        guarded = asyncio.current_task()
        beat = asyncio.ensure_future(self._heartbeat(lease, lost, guarded))
        try:
            yield lease
        except asyncio.CancelledError:
            if lost.is_set():
                raise LeaseLost(f"lease on {session_id!r} lost mid-operation") from None
            raise
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            if not lost.is_set():
                await self.release(self.held.get(session_id, lease))

    async def _heartbeat(
        self, lease: Lease, lost: asyncio.Event, guarded: asyncio.Task[Any] | None,
    ) -> None:
        current: Lease | None = lease
        while current is not None:
            await asyncio.sleep(self.ttl_s / _HEARTBEATS_PER_TTL)
            current = await self.renew(current)
        lost.set()
        if guarded is not None:
            guarded.cancel(CANCEL_WITHOUT_CHECKPOINT)

    def guard(self) -> Callable[[str], contextlib.AbstractAsyncContextManager[Any]]:
        """A :class:`Session` guard that holds this manager's lease per operation."""
        return self.hold
