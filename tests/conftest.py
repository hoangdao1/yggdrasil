"""Shared pytest configuration for the yggdrasil test suite.

Registers a ``live_llm`` marker for tests that hit a real LLM backend. Such
tests are skipped by default; set ``YGG_LIVE_LLM=1`` to run them.

Usage:

    @pytest.mark.live_llm
    async def test_critic_flags_hype():
        app = GraphApp()  # real backend
        ...

Run live tests with:

    YGG_LIVE_LLM=1 pytest -m live_llm
"""

from __future__ import annotations

import os

import pytest

# Many tests build a GraphExecutor without passing a backend; the default
# Anthropic backend only needs a key to be *constructed* (those tests never
# call it). A placeholder keeps the suite hermetic on machines and CI runners
# without a real key. Live tests still need a real one (set in the env).
if not os.environ.get("YGG_LIVE_LLM"):
    os.environ.setdefault("ANTHROPIC_API_KEY", "test-placeholder-not-a-real-key")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live_llm: test hits a real LLM backend; gated by YGG_LIVE_LLM=1",
    )


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    if os.environ.get("YGG_LIVE_LLM"):
        return
    skip = pytest.mark.skip(reason="live LLM test; set YGG_LIVE_LLM=1 to run")
    for item in items:
        if "live_llm" in item.keywords:
            item.add_marker(skip)
