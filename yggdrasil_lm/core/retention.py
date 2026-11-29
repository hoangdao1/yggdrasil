"""Bounded growth for long-lived execution contexts.

A context that serves one request is thrown away afterwards; a context that
serves a session for weeks must not grow without limit. ``RetentionPolicy``
names a ceiling for every per-context collection, and :func:`apply_retention`
enforces them at well-defined points (end of a run, before a checkpoint) —
never in the executor's hot path.

Every limit defaults to ``None`` (unbounded), which is exactly the behaviour of
a context without a policy.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from yggdrasil_lm.core.executor import ExecutionContext, TraceEvent
    from yggdrasil_lm.core.store import GraphStore

OutputsScope = Literal["context", "run"]

# ctx.state.metadata keys owned by this module.
TRACE_EVICTED_KEY = "_trace_evicted"
IDEMPOTENCY_WRITTEN_KEY = "_idempotency_written_at"
CHECKPOINT_SEQ_KEY = "_checkpoint_seq"

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class RetentionPolicy:
    """Ceilings for the collections a long-lived context accumulates.

    - ``trace_limit``: keep at most this many trace events in memory. Whole
      top-level spans are evicted oldest-first, so a kept ``agent_start`` always
      keeps its children. Hooks already received every event at emit time.
    - ``idempotency_limit`` / ``idempotency_ttl_seconds``: LRU size and age cap
      for the tool/transform idempotency cache. An expired entry is never served.
    - ``outputs_scope``: ``"run"`` clears ``ctx.outputs`` at the start of every
      fresh ``run()`` (a resume keeps them); ``"context"`` keeps them forever.
    - ``checkpoints_per_session``: keep only the newest K checkpoints (and their
      offloaded blobs) of the session in the store.
    - ``hard_delete_pruned``: delete pruned checkpoint nodes instead of expiring
      them (expired nodes stay in the store, invisible to normal reads).
    """

    trace_limit: int | None = None
    idempotency_limit: int | None = None
    idempotency_ttl_seconds: float | None = None
    outputs_scope: OutputsScope = "context"
    checkpoints_per_session: int | None = None
    hard_delete_pruned: bool = False

    @property
    def is_default(self) -> bool:
        return self == RetentionPolicy()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RetentionPolicy:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (data or {}).items() if k in known})


# ---------------------------------------------------------------------------
# Idempotency cache — TTL + LRU, values stay in their historical raw shape
# ---------------------------------------------------------------------------

def _written_at(ctx: ExecutionContext) -> dict[str, str]:
    written: dict[str, str] = ctx.state.metadata.setdefault(IDEMPOTENCY_WRITTEN_KEY, {})
    return written


def _is_expired(ctx: ExecutionContext, key: str, now: datetime) -> bool:
    ttl = ctx.retention.idempotency_ttl_seconds
    stamp = _written_at(ctx).get(key)
    if ttl is None or stamp is None:
        return False
    return now - datetime.fromisoformat(stamp) > timedelta(seconds=ttl)


def idempotency_get(
    ctx: ExecutionContext, key: str, *, now: Clock = utc_now,
) -> tuple[bool, Any]:
    """``(hit, value)`` for ``key``; an expired entry is dropped and is a miss."""
    cache = ctx.state.idempotency_cache
    if not key or key not in cache:
        return False, None
    if _is_expired(ctx, key, now()):
        cache.pop(key, None)
        _written_at(ctx).pop(key, None)
        return False, None
    value = cache.pop(key)       # re-insert: dict order is the LRU order
    cache[key] = value
    return True, value


def idempotency_put(
    ctx: ExecutionContext, key: str, value: Any, *, now: Clock = utc_now,
) -> None:
    if not key:
        return
    cache = ctx.state.idempotency_cache
    cache.pop(key, None)
    cache[key] = value
    _written_at(ctx)[key] = now().isoformat()
    _evict_idempotency_overflow(ctx)


def _evict_idempotency_overflow(ctx: ExecutionContext) -> None:
    limit = ctx.retention.idempotency_limit
    cache = ctx.state.idempotency_cache
    if limit is None or len(cache) <= limit:
        return
    written = _written_at(ctx)
    for key in list(cache)[: len(cache) - limit]:
        cache.pop(key, None)
        written.pop(key, None)


def _evict_expired_idempotency(ctx: ExecutionContext, now: datetime) -> None:
    cache = ctx.state.idempotency_cache
    written = _written_at(ctx)
    for key in [k for k in cache if _is_expired(ctx, k, now)]:
        cache.pop(key, None)
        written.pop(key, None)


# ---------------------------------------------------------------------------
# Trace rotation — evict whole top-level spans, oldest first
# ---------------------------------------------------------------------------

def _root_of(event: TraceEvent, by_id: dict[str, TraceEvent]) -> str:
    seen: set[str] = set()
    current = event
    while current.parent_event_id in by_id and current.event_id not in seen:
        seen.add(current.event_id)
        current = by_id[current.parent_event_id]
    return current.event_id


def _span_groups(trace: list[TraceEvent]) -> dict[str, list[TraceEvent]]:
    """Top-level span id → its events, in first-seen (chronological) order."""
    by_id = {e.event_id: e for e in trace}
    groups: dict[str, list[TraceEvent]] = {}
    for event in trace:
        groups.setdefault(_root_of(event, by_id), []).append(event)
    return groups


def rotate_trace(ctx: ExecutionContext) -> int:
    """Evict the oldest whole spans until the trace fits; returns events evicted.

    The newest span is never evicted, so a single span larger than the limit is
    kept intact rather than torn.
    """
    limit = ctx.retention.trace_limit
    if limit is None or len(ctx.trace) <= limit:
        return 0
    groups = list(_span_groups(ctx.trace).values())
    evicted_ids: set[str] = set()
    remaining = len(ctx.trace)
    for group in groups[:-1]:
        if remaining <= limit:
            break
        evicted_ids.update(e.event_id for e in group)
        remaining -= len(group)
    ctx.trace[:] = [e for e in ctx.trace if e.event_id not in evicted_ids]
    meta = ctx.state.metadata
    meta[TRACE_EVICTED_KEY] = int(meta.get(TRACE_EVICTED_KEY, 0)) + len(evicted_ids)
    return len(evicted_ids)


# ---------------------------------------------------------------------------
# Entry points used by the executor
# ---------------------------------------------------------------------------

def begin_fresh_run(ctx: ExecutionContext) -> None:
    """Hook for the start of a fresh ``run()`` (never called on resume)."""
    if ctx.retention.outputs_scope == "run":
        ctx.outputs.clear()
        ctx.state.data.pop("_last_node_id", None)
        ctx.state.data.pop("_last_output", None)


def apply_retention(ctx: ExecutionContext, *, now: Clock = utc_now) -> None:
    """Enforce every in-memory ceiling of ``ctx.retention``."""
    if ctx.retention.is_default:
        return
    _evict_expired_idempotency(ctx, now())
    _evict_idempotency_overflow(ctx)
    rotate_trace(ctx)


def next_checkpoint_seq(ctx: ExecutionContext) -> int:
    seq = int(ctx.state.metadata.get(CHECKPOINT_SEQ_KEY, 0)) + 1
    ctx.state.metadata[CHECKPOINT_SEQ_KEY] = seq
    return seq


# ---------------------------------------------------------------------------
# Store-side pruning
# ---------------------------------------------------------------------------

def _checkpoint_sort_key(node: Any) -> tuple[int, str]:
    return int(node.attributes.get("seq", 0)), node.valid_at.isoformat()


async def session_checkpoints(store: GraphStore, session_id: str) -> list[Any]:
    """The session's live checkpoint nodes, oldest first."""
    nodes = await store.list_nodes(group_id=session_id, only_valid=True)
    checkpoints = [n for n in nodes if n.attributes.get("origin") == "checkpoint"]
    return sorted(checkpoints, key=_checkpoint_sort_key)


async def _drop_nodes(store: GraphStore, node_ids: Iterable[str], *, hard: bool) -> int:
    count = 0
    for node_id in node_ids:
        await (store.delete_node(node_id) if hard else store.expire_node(node_id))
        count += 1
    return count


async def prune_checkpoints(
    store: GraphStore, session_id: str, *, keep: int, hard: bool = False,
) -> int:
    """Drop all but the newest ``keep`` checkpoints (and their blobs); returns count dropped."""
    checkpoints = await session_checkpoints(store, session_id)
    doomed = {n.node_id for n in checkpoints[: max(len(checkpoints) - keep, 0)]}
    if not doomed:
        return 0
    nodes = await store.list_nodes(group_id=session_id, only_valid=True)
    blobs = [
        n.node_id for n in nodes
        if n.attributes.get("origin") == "checkpoint_blob"
        and n.attributes.get("checkpoint_id") in doomed
    ]
    return await _drop_nodes(store, [*doomed, *blobs], hard=hard)


async def prune_session(
    store: GraphStore,
    session_id: str,
    *,
    keep_checkpoints: int = 1,
    runtime_nodes_older_than: timedelta | None = None,
    hard: bool = False,
    now: Clock = utc_now,
) -> int:
    """Housekeeping for one session: old checkpoints and (optionally) aged runtime nodes."""
    dropped = await prune_checkpoints(store, session_id, keep=keep_checkpoints, hard=hard)
    if runtime_nodes_older_than is None:
        return dropped
    cutoff = now() - runtime_nodes_older_than
    nodes = await store.list_nodes(group_id=session_id, only_valid=True)
    aged = [
        n.node_id for n in nodes
        if n.attributes.get("origin") == "runtime" and n.valid_at < cutoff
        and n.attributes.get("kind") != "memory"      # long-term memory is kept
    ]
    return dropped + await _drop_nodes(store, aged, hard=hard)
