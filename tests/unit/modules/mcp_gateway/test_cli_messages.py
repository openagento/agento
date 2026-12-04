"""The connector CLI says what the panel says (one catalog) and exits 1 when a sync or a refusal failed."""
from __future__ import annotations

import argparse
from unittest.mock import MagicMock, patch

import pytest

from agento.modules.mcp_gateway.src import commands, service


def _run(command, **args):
    with patch.object(commands, "_load_framework_config", return_value=({}, None, None)), \
            patch.object(commands, "get_connection_or_exit", return_value=MagicMock()):
        command().execute(argparse.Namespace(**args))


def _created():
    return {"identifier": "docs", "id": 1}


def test_a_failed_first_sync_exits_1_with_the_panel_sentence(capsys):
    result = service.DiscoveryResult(False, "connector_egress_denied", {})
    with patch.object(service, "create_connector", return_value=_created()), \
            patch.object(service, "discover", return_value=result), pytest.raises(SystemExit) as exit_:
        _run(commands.ConnectorAddCommand, identifier="docs", name="Docs", url="http://x", auth="none",
             header=[], secret_header=[])
    out = capsys.readouterr().out
    assert exit_.value.code == 1
    assert "The network rules do not allow this address." in out
    assert "connector_egress_denied" not in out


def test_an_ok_sync_exits_0(capsys):
    result = service.DiscoveryResult(True, None, {"added": 1})
    with patch.object(commands, "_find", return_value=1), patch.object(service, "discover", return_value=result):
        _run(commands.ConnectorSyncCommand, identifier="docs", cron=False)
    assert "sync: ok" in capsys.readouterr().out


def test_sync_of_all_exits_1_for_a_manual_run_and_0_for_the_cron(capsys):
    results = [("a", service.DiscoveryResult(True, None, {})), ("b", service.DiscoveryResult(False, "connector_unavailable", {}))]
    with patch.object(service, "sync_all_enabled", return_value=results):
        with pytest.raises(SystemExit):
            _run(commands.ConnectorSyncCommand, identifier=None, cron=False)
        _run(commands.ConnectorSyncCommand, identifier=None, cron=True)
    assert "The server did not answer." in capsys.readouterr().out


def test_a_refusal_prints_the_sentence_with_its_parameters(capsys):
    error = service.ConnectorError(400, "dup", code="CONNECTOR_DUPLICATE_HEADER", params={"name": "x-a"})
    with patch.object(service, "create_connector", side_effect=error), pytest.raises(SystemExit) as exit_:
        _run(commands.ConnectorAddCommand, identifier="docs", name="Docs", url="http://x", auth="none",
             header=[], secret_header=[])
    assert exit_.value.code == 1
    assert capsys.readouterr().err.strip() == "Error: The header x-a appears twice."


def test_one_id_sync_follows_the_same_cron_policy_and_test_keeps_exit_0():
    bad = service.DiscoveryResult(False, "connector_unavailable", {})
    with patch.object(commands, "_find", return_value=1), patch.object(service, "discover", return_value=bad):
        _run(commands.ConnectorSyncCommand, identifier="docs", cron=True)
        _run(commands.ConnectorTestCommand, identifier="docs")
        with pytest.raises(SystemExit) as exit_:
            _run(commands.ConnectorSyncCommand, identifier="docs", cron=False)
    assert exit_.value.code == 1
