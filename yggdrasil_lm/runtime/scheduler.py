"""Durable timers, cron triggers, and approval deadlines.

Schedules live in the store's key-value table (``schedule:<id>``), so they
survive restarts and are shared by every worker. Firing is claimed with
``compare_and_set`` before anything runs, so a schedule fires once even when
several workers tick at the same moment.

Approval deadlines work the same way: after each operation the runtime writes
``approval_due:<session_id>`` with the earliest pending ``ApprovalTask.due_at``;
a tick claims overdue entries and asks the session to escalate.

The cron dialect is the classic 5-field subset — minute hour day-of-month month
day-of-week — with ``*``, ``*/n``, ``a-b``, ``a-b/n`` and ``a,b,c``. Day-of-week
0 and 7 are Sunday. As in cron, when both day fields are restricted a day
matches if *either* does. Times are UTC.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from yggdrasil_lm.core.store import GraphStore

SCHEDULE_PREFIX = "schedule:"
APPROVAL_DUE_PREFIX = "approval_due:"

# (min, max) per cron field, in field order.
_FIELD_BOUNDS: tuple[tuple[int, int], ...] = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_CRON_FIELDS = len(_FIELD_BOUNDS)
_SUNDAY_ALIAS = 7
_MAX_SEARCH_DAYS = 366 * 5   # Feb 29 on a Monday can take years; give up past that


class CronError(ValueError):
    """The cron expression is malformed or can never fire."""


def _parse_part(part: str, low: int, high: int) -> set[int]:
    body, _, step_raw = part.partition("/")
    step = int(step_raw) if step_raw else 1
    if step < 1:
        raise CronError(f"bad step in {part!r}")
    if body == "*":
        start, end = low, high
    elif "-" in body:
        a, b = body.split("-", 1)
        start, end = int(a), int(b)
    else:
        start = int(body)
        end = high if step_raw else start
    if not (low <= start <= end <= high):
        raise CronError(f"{part!r} outside {low}-{high}")
    return set(range(start, end + 1, step))


def _parse_field(text: str, bounds: tuple[int, int]) -> set[int]:
    try:
        return set().union(*(_parse_part(p, *bounds) for p in text.split(",")))
    except ValueError as exc:
        raise CronError(f"bad cron field {text!r}: {exc}") from exc


@dataclass(frozen=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]        # 0 = Sunday
    days_restricted: bool
    weekdays_restricted: bool

    @classmethod
    def parse(cls, expr: str) -> CronSpec:
        parts = expr.split()
        if len(parts) != _CRON_FIELDS:
            raise CronError(f"cron needs {_CRON_FIELDS} fields, got {expr!r}")
        mins, hours, days, months, dows = (
            _parse_field(text, bounds) for text, bounds in zip(parts, _FIELD_BOUNDS)
        )
        weekdays = {0 if d == _SUNDAY_ALIAS else d for d in dows}
        return cls(
            frozenset(mins), frozenset(hours), frozenset(days), frozenset(months),
            frozenset(weekdays), parts[2] != "*", parts[4] != "*",
        )

    def _day_matches(self, day: datetime) -> bool:
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        if self.days_restricted and self.weekdays_restricted:
            return dom or dow
        return dom and dow

    def next_after(self, after: datetime) -> datetime:
        """The first matching minute strictly after ``after`` (UTC)."""
        start = (after.astimezone(UTC) + timedelta(minutes=1)).replace(second=0, microsecond=0)
        day = start.replace(hour=0, minute=0)
        for _ in range(_MAX_SEARCH_DAYS):
            if day.month in self.months and self._day_matches(day):
                hit = self._first_time_on(day, start)
                if hit is not None:
                    return hit
            day += timedelta(days=1)
        raise CronError("cron expression never fires")

    def _first_time_on(self, day: datetime, not_before: datetime) -> datetime | None:
        candidates = (
            day.replace(hour=h, minute=m)
            for h in sorted(self.hours) for m in sorted(self.minutes)
        )
        return next((c for c in candidates if c >= not_before), None)


def _epoch(dt: datetime) -> float:
    return dt.timestamp()


class Scheduler:
    """Store-backed schedule table with claim-before-fire semantics."""

    def __init__(self, store: GraphStore, *, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.clock = clock

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC)

    async def once(
        self, session_id: str, query: Any, *, at: datetime, state: dict[str, Any] | None = None,
    ) -> str:
        """Fire ``query`` into ``session_id`` once at ``at``; returns the schedule id."""
        return await self._add({
            "session_id": session_id, "query": query, "state": state,
            "kind": "once", "next_fire": _epoch(at),
        })

    async def every(
        self, session_id: str, query: Any, *, cron: str, state: dict[str, Any] | None = None,
    ) -> str:
        """Fire ``query`` into ``session_id`` on a cron schedule; returns the schedule id."""
        nxt = CronSpec.parse(cron).next_after(self._now())
        return await self._add({
            "session_id": session_id, "query": query, "state": state,
            "kind": "cron", "cron": cron, "next_fire": _epoch(nxt),
        })

    async def _add(self, entry: dict[str, Any]) -> str:
        schedule_id = uuid.uuid4().hex
        await self.store.kv_set(SCHEDULE_PREFIX + schedule_id, {**entry, "last_fired_at": None})
        return schedule_id

    async def cancel(self, schedule_id: str) -> None:
        await self.store.kv_delete(SCHEDULE_PREFIX + schedule_id)

    async def list_schedules(self) -> dict[str, dict[str, Any]]:
        rows = await self.store.kv_scan(SCHEDULE_PREFIX)
        return {k.removeprefix(SCHEDULE_PREFIX): v for k, v in rows.items()}

    def _advanced(self, entry: dict[str, Any], now: float) -> dict[str, Any] | None:
        """The entry after firing — None for a one-shot (it is removed)."""
        if entry.get("kind") != "cron":
            return None
        nxt = CronSpec.parse(entry["cron"]).next_after(datetime.fromtimestamp(now, UTC))
        return {**entry, "next_fire": _epoch(nxt), "last_fired_at": now}

    async def claim_due(self) -> list[dict[str, Any]]:
        """Claim and return every due schedule entry (each claimed by one worker only)."""
        now = self.clock()
        claimed: list[dict[str, Any]] = []
        for key, entry in (await self.store.kv_scan(SCHEDULE_PREFIX)).items():
            if float(entry.get("next_fire", 0)) > now:
                continue
            if await self.store.compare_and_set(key, entry, self._advanced(entry, now)):
                claimed.append({**entry, "schedule_id": key.removeprefix(SCHEDULE_PREFIX)})
        return claimed

    # ------------------------------------------------------------------
    # Approval deadlines
    # ------------------------------------------------------------------

    async def track_approval_due(self, session_id: str, due_at: datetime | None) -> None:
        key = APPROVAL_DUE_PREFIX + session_id
        if due_at is None:
            await self.store.kv_delete(key)
        else:
            await self.store.kv_set(key, {"due_at": _epoch(due_at)})

    async def claim_overdue_approvals(self) -> list[str]:
        """Session ids whose earliest approval deadline passed (claimed exactly once)."""
        now = self.clock()
        claimed: list[str] = []
        for key, entry in (await self.store.kv_scan(APPROVAL_DUE_PREFIX)).items():
            if float(entry.get("due_at", 0)) > now:
                continue
            if await self.store.compare_and_set(key, entry, None):
                claimed.append(key.removeprefix(APPROVAL_DUE_PREFIX))
        return claimed
