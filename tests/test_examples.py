from __future__ import annotations

import pytest

from examples._stub_backend import SequenceBackend, end_turn
from examples.always_on_runtime import run_demo as run_always_on_runtime
from examples.approval_workflow import run_demo as run_approval_workflow
from examples.builder_echo import run_demo as run_builder_echo
from examples.chat_session import run_demo as run_chat_session
from examples.deterministic_routing import run_demo as run_deterministic_routing
from examples.durable_restart import run_demo as run_durable_restart
from examples.neurosymbolic_pipeline import main as run_neurosymbolic
from examples.parallel_workers import run_demo as run_parallel_workers
from examples.research_pipeline import run_pipeline


@pytest.mark.asyncio
async def test_neurosymbolic_pipeline_example_runs():
    """Smoke-test the neurosymbolic example (offline StubBackend, no API key)."""
    await run_neurosymbolic()


@pytest.mark.asyncio
async def test_builder_echo_example_runs():
    await run_builder_echo()


@pytest.mark.asyncio
async def test_deterministic_routing_example_runs():
    await run_deterministic_routing()


@pytest.mark.asyncio
async def test_approval_workflow_example_runs():
    await run_approval_workflow()


@pytest.mark.asyncio
async def test_parallel_workers_example_runs():
    await run_parallel_workers()


@pytest.mark.asyncio
async def test_research_pipeline_example_runs():
    """Smoke-test the research pipeline with a stub backend (no API key required)."""
    backend = SequenceBackend([
        end_turn("Research complete. SYNTHESIS NEEDED"),
        end_turn("Synthesis report complete."),
    ])
    await run_pipeline("test query", backend=backend)




@pytest.mark.asyncio
async def test_durable_restart_example_runs(tmp_path):
    assert await run_durable_restart(tmp_path / "w.db") == "Refund issued."


@pytest.mark.asyncio
async def test_chat_session_example_runs(tmp_path):
    replies = await run_chat_session(tmp_path / "c.db")
    assert "knows tea=True" in replies[-1]


@pytest.mark.asyncio
async def test_always_on_runtime_example_runs(tmp_path):
    result = await run_always_on_runtime(tmp_path / "r.db")
    assert result["replies"] == 3  # noqa: PLR2004
    assert result["escalated_to"] == "director"
