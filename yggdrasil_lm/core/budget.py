"""Rolling token / call budgets for long-lived contexts.

Per-turn limits (``max_tokens``, iteration caps) bound one call; an always-on
agent also needs a ceiling over *time* — e.g. "at most 2M tokens per hour per
session" — so a runaway loop or an abusive caller cannot spend without bound.

Usage reported by the backend (``LLMResponse.usage``) is recorded on the
context after every LLM call; :func:`check_budget` runs before each call and
raises :class:`BudgetExceeded` with ``retry_after_s`` once the window is spent.

The run stops with an error rather than pausing: pausing inside an agent's
tool loop would discard the loop's in-flight messages, so a clean failure that
the caller can retry after ``retry_after_s`` is the honest outcome. Cost in
money is deliberately not modelled — prices vary per provider and model; derive
it from the recorded token totals if you need it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from yggdrasil_lm.core.executor import ExecutionContext

USAGE_KEY = "usage"              # lifetime totals, in ctx.state.metadata
_USAGE_LOG_KEY = "_usage_log"    # [[epoch, tokens], ...] inside the window


@dataclass(frozen=True)
class Budget:
    tokens_per_window: int | None = None
    calls_per_window: int | None = None
    window_s: float = 3600.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Budget | None:
        if not data:
            return None
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class BudgetExceeded(RuntimeError):
    def __init__(self, what: str, used: int, limit: int, retry_after_s: float) -> None:
        self.what = what
        self.used = used
        self.limit = limit
        self.retry_after_s = retry_after_s
        super().__init__(
            f"{what} budget exhausted ({used}/{limit} in window); retry in {retry_after_s:.0f}s"
        )


class UsageLedger:
    """A rolling window of ``(epoch, tokens)`` entries — one per LLM call."""

    def __init__(self, entries: list[list[float]] | None = None) -> None:
        self.entries: list[list[float]] = entries if entries is not None else []

    def add(self, tokens: int, now: float) -> None:
        self.entries.append([now, float(tokens)])

    def prune(self, window_s: float, now: float) -> None:
        self.entries[:] = [e for e in self.entries if e[0] > now - window_s]

    def check(self, budget: Budget, now: float) -> None:
        self.prune(budget.window_s, now)
        if not self.entries:
            return
        retry = self.entries[0][0] + budget.window_s - now
        tokens = int(sum(e[1] for e in self.entries))
        limits = (
            ("token", tokens, budget.tokens_per_window),
            ("call", len(self.entries), budget.calls_per_window),
        )
        for what, used, limit in limits:
            if limit is not None and used >= limit:
                raise BudgetExceeded(what, used, limit, max(retry, 0.0))


def usage_tokens(usage: dict[str, int]) -> int:
    return int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))


def _ledger(ctx: ExecutionContext) -> UsageLedger:
    return UsageLedger(ctx.state.metadata.setdefault(_USAGE_LOG_KEY, []))


def record_usage(
    ctx: ExecutionContext, usage: dict[str, int], *, now: Callable[[], float] = time.time,
) -> None:
    """Add one LLM call's usage to the context's totals and rolling window."""
    totals = ctx.state.metadata.setdefault(USAGE_KEY, {})
    for key in ("input_tokens", "output_tokens"):
        totals[key] = int(totals.get(key, 0)) + int(usage.get(key, 0))
    totals["calls"] = int(totals.get("calls", 0)) + 1
    ledger = _ledger(ctx)
    ledger.add(usage_tokens(usage), now())
    if ctx.budget is not None:
        ledger.prune(ctx.budget.window_s, now())


def check_budget(ctx: ExecutionContext, *, now: Callable[[], float] = time.time) -> None:
    """Raise :class:`BudgetExceeded` when ``ctx.budget``'s window is spent."""
    if ctx.budget is not None:
        _ledger(ctx).check(ctx.budget, now())
