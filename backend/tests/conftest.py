"""
Shared pytest fixtures.

The AI judge makes a live LLM call whenever an API key is present in the environment.
Tests must be deterministic and offline, so the judge is pinned to its heuristic
fallback unless a test opts in with the `live_judge` marker and mocks the HTTP call.
Learned threshold adjustments are also cleared between tests.
"""

import pytest

from app.connector.evaluators import ai_judge, universal_vector_engine


def pytest_configure(config):
    config.addinivalue_line("markers", "live_judge: exercise the LLM judge code path (HTTP is mocked)")


@pytest.fixture(autouse=True)
def _offline_judge(request, monkeypatch):
    if "live_judge" not in request.keywords:
        monkeypatch.setattr(ai_judge, "_resolve_judge_config", lambda *args, **kwargs: None)
    yield


@pytest.fixture(autouse=True)
def _reset_threshold_adjustments():
    universal_vector_engine.set_threshold_adjustments({})
    yield
    universal_vector_engine.set_threshold_adjustments({})
