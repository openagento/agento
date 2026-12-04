"""Fixtures shared by the framework unit tests."""
from __future__ import annotations

import pytest


@pytest.fixture
def reset_deltas():
    """No delta worker thread, queue or generation leaks into or out of the test."""
    from agento.framework import execution_deltas

    execution_deltas._reset_for_tests()
    yield
    execution_deltas._reset_for_tests()


@pytest.fixture
def toolbox_only_run_config(monkeypatch):
    """A test that builds a run with a stub adapter has no `direct_mcp_servers`: the real check would refuse it.
    Use it with `pytestmark = pytest.mark.usefixtures("toolbox_only_run_config")`."""
    monkeypatch.setattr("agento.framework.harness.refuse_direct_mcp_servers", lambda *args, **kwargs: None)
