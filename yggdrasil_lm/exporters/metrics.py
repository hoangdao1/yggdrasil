"""OpenTelemetry metrics for an :class:`~yggdrasil_lm.runtime.AgentRuntime`.

Registers observable gauges that read ``runtime.health()`` on each collection,
so whatever MeterProvider the application configured (Prometheus, OTLP, …)
sees live load without any polling code::

    from yggdrasil_lm.exporters.metrics import register_runtime_metrics
    register_runtime_metrics(runtime)            # uses the global MeterProvider

Requires: pip install 'yggdrasil_lm[observe]'
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

# health() key → (metric name, description, unit)
RUNTIME_GAUGES: dict[str, tuple[str, str, str]] = {
    "active_sessions": ("ygg.runtime.active_sessions", "Sessions with a live worker", "1"),
    "busy_sessions": ("ygg.runtime.busy_sessions", "Sessions running an operation", "1"),
    "queue_depth": ("ygg.runtime.queue_depth", "Inputs waiting in session queues", "1"),
    "leases_held": ("ygg.runtime.leases_held", "Session leases held by this worker", "1"),
    "oldest_pause_age_s": ("ygg.runtime.oldest_pause_age", "Age of the oldest paused session", "s"),
    "window_tokens": ("ygg.runtime.window_tokens", "Tokens spent in the budget window", "1"),
    "uptime_s": ("ygg.runtime.uptime", "Seconds since the runtime started", "s"),
}


def _observer(runtime: Any, key: str, observation: Any) -> Callable[[Any], Iterable[Any]]:
    def observe(_options: Any) -> Iterable[Any]:
        value = runtime.health().get(key)
        if value is None:
            return []
        return [observation(value, {"worker_id": runtime.worker_id})]
    return observe


def register_runtime_metrics(runtime: Any, meter: Any = None) -> list[Any]:
    """Create one observable gauge per health figure; returns the instruments."""
    from opentelemetry import metrics
    from opentelemetry.metrics import Observation

    meter = meter or metrics.get_meter("yggdrasil_lm.runtime")
    return [
        meter.create_observable_gauge(
            name, callbacks=[_observer(runtime, key, Observation)],
            description=description, unit=unit,
        )
        for key, (name, description, unit) in RUNTIME_GAUGES.items()
    ]
