"""The Python ``ConnectorGate`` and the toolbox ``dynamicToolGate`` read ONE truth table:
``tests/fixtures/mcp_gate_parity.json`` (the JS side is ``gate-parity.test.js``). Two gates that disagree are
fail-open on one side (SEC-9)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agento.modules.mcp_gateway.src.gate import ConnectorGate

_CASES = json.loads((Path(__file__).resolve().parents[3] / "fixtures" / "mcp_gate_parity.json").read_text())["cases"]


class _Cursor:
    def __init__(self, case):
        self.case, self.rows = case, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        if "FROM mcp_connector_tool" in sql:
            self.rows = [{"module_tool_id": int(i), "identifier": c} for i, c in self.case["bindings"].items()
                         if int(i) in params]
        else:
            self.rows = [{"identifier": c["identifier"]} for c in self.case["connectors"] if c["synced"]]

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, case):
        self.case = case

    def cursor(self):
        return _Cursor(self.case)


@pytest.mark.parametrize("case", _CASES, ids=[c["why"] for c in _CASES])
def test_gate_matches_the_shared_table(case):
    assert ConnectorGate().accepted(_Conn(case), case["rows"]) == set(case["accepted"])
