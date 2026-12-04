"""A connector tool through the real toolbox dispatcher, the real registry, the real database and a real MCP server
(plan 10, D-MCP-GW-1): off until enabled, audited, refused per call after a disable or a changed contract, stubbed
with no upstream call, and one upstream session for each agent session."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agento.framework.test_run import resolve_run_policy
from agento.framework.toolbox_capability import issue_capability

from .conftest import _test_connection

_DRIVER = Path(__file__).parent / "node" / "mcp_gateway_flow.mjs"
_SRC = "module:mcp_gateway"
pytestmark = pytest.mark.xdist_group("mcp_gateway_sync")
SCHEMA = {"type": "object", "properties": {"q": {"type": "string"}}}
ECHO = {"name": "echo", "description": "echo tool", "inputSchema": SCHEMA}


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setenv("AGENTO_TEST_MODE_ENABLED", "1")
    c = _test_connection(autocommit=True)
    _clean(c)
    yield c
    _clean(c)
    c.close()


def _clean(c):
    with c.cursor() as cur:
        cur.execute("DELETE FROM mcp_connector")
        cur.execute("DELETE FROM module_tool WHERE module = 'mcp_gateway'")
        cur.execute("DELETE FROM tool_catalog WHERE source = %s", (_SRC,))
        cur.execute("DELETE FROM tool_invocation")
        cur.execute("DELETE FROM toolbox_capability")
        cur.execute("DELETE FROM core_config_data WHERE path LIKE 'tools/gw%%' OR path LIKE 'mcp_gateway/%%'")
        cur.execute("DELETE FROM agent_view WHERE code LIKE 'flow-%%'")
        cur.execute("DELETE FROM workspace WHERE code = 'flow-ws'")


def _world(c):
    with c.cursor() as cur:
        cur.execute("INSERT INTO workspace (code, label) VALUES ('flow-ws', 'f')")
        ws = cur.lastrowid
        views = []
        for code in ("flow-a", "flow-b"):
            cur.execute("INSERT INTO agent_view (workspace_id, code, label) VALUES (%s, %s, %s)", (ws, code, code))
            views.append(cur.lastrowid)
        cur.execute("INSERT INTO mcp_connector (identifier, name, url, auth_type, public_headers) "
                    "VALUES ('gw', 'GW', 'http://placeholder', 'none', '{}')")
        cid = cur.lastrowid
        # The fixture is on a private address: the operator allow-list opens that range, as a deployment would.
        cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted) VALUES "
                    "('default', 0, 'mcp_gateway/network/allowed_private_hosts', '127.0.0.0/8', 0)")
    return views, cid


def _enable(c, view, *names):
    """The master switch (no `__`) is read at the default scope only (TBX-2); a tool, at the view's scope."""
    with c.cursor() as cur:
        for name in names:
            scope, sid = ("agent_view", view) if "__" in name else ("default", 0)
            cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted) VALUES "
                        "(%s, %s, %s, '1', 0) ON DUPLICATE KEY UPDATE value = '1'", (scope, sid, f"tools/{name}/is_enabled"))


def _token(c, view, test_config=None):
    return issue_capability(c, kind="mcp_interactive", agent_view_id=view, ttl_seconds=600,
                            allowed_transports=["http"], test_config=test_config)


def _run(*steps):
    done = subprocess.run(["node", str(_DRIVER)], input=json.dumps({"steps": list(steps)}),
                          capture_output=True, text=True, timeout=120, env=os.environ)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])   # the toolbox modules log a few lines first


def _audit(c):
    with c.cursor() as cur:
        cur.execute("SELECT tool_name, outcome, stubbed, agent_view_id FROM tool_invocation ORDER BY id")
        return cur.fetchall()


def _tools():
    return {"state": {"tools": [ECHO]}}


def test_off_until_enabled_then_audited_then_refused_after_a_disable(conn):
    (view, _), cid = _world(conn)
    token = _token(conn, view)
    off = _run({"point": cid}, _tools(), {"sync": cid}, {"open": "s", "token": token},
               {"call": "s", "tool": "gw__echo", "args": {"q": "x"}})
    assert (off["out"][-1]["ok"], off["out"][-1]["code"]) == (False, "not_found")   # off until enabled
    assert off["calls"] == 0

    _enable(conn, view, "gw", "gw__echo")
    token = _token(conn, view)
    on = _run({"point": cid}, _tools(), {"sync": cid}, {"open": "s", "token": token},
              {"call": "s", "tool": "gw__echo", "args": {"q": "x"}},
              # Disabled during the session: the very next call is refused, and the server hears nothing.
              {"sql": "UPDATE core_config_data SET value = '0' WHERE path = 'tools/gw__echo/is_enabled'"},
              {"call": "s", "tool": "gw__echo", "args": {"q": "y"}})
    assert on["out"][4] == {"ok": True, "code": None, "message": None, "text": '{"q":"x"}'}
    assert (on["out"][-1]["ok"], on["out"][-1]["code"]) == (False, "not_found")
    assert on["calls"] == 1
    assert [(a["tool_name"], a["outcome"], a["stubbed"], a["agent_view_id"]) for a in _audit(conn)] == [
        ("gw__echo", "not_found", 0, view), ("gw__echo", "ok", 0, view), ("gw__echo", "not_found", 0, view)]


def test_a_changed_contract_is_refused_per_call_until_it_is_reviewed(conn):
    (view, _), cid = _world(conn)
    _enable(conn, view, "gw", "gw__echo")
    token = _token(conn, view)
    changed = {**ECHO, "description": "echo tool, now different"}
    res = _run({"point": cid}, _tools(), {"sync": cid}, {"open": "s", "token": token},
               {"call": "s", "tool": "gw__echo", "args": {"q": "1"}},
               {"state": {"tools": [changed]}}, {"sync": cid},
               {"call": "s", "tool": "gw__echo", "args": {"q": "2"}},
               {"open": "t", "token": token}, {"call": "t", "tool": "gw__echo", "args": {"q": "3"}})
    assert res["out"][4]["ok"] is True
    assert (res["out"][7]["ok"], res["out"][7]["code"]) == (False, "unavailable")   # the open session
    assert res["out"][-1]["code"] == "not_found"        # a new session does not list it either
    assert res["calls"] == 1


def test_a_failed_sync_keeps_the_rows_and_the_tool_keeps_working(conn):
    (view, _), cid = _world(conn)
    _enable(conn, view, "gw", "gw__echo")
    token = _token(conn, view)
    res = _run({"point": cid}, _tools(), {"sync": cid}, {"state": {"mode": "401"}}, {"sync": cid},
               {"state": {"mode": "ok"}}, {"open": "s", "token": token},
               {"call": "s", "tool": "gw__echo", "args": {"q": "k"}})
    assert res["out"][4]["ok"] is False, res
    assert res["out"][-1]["ok"] is True


def test_a_stubbed_run_makes_no_upstream_call_and_is_audited_as_stubbed(conn):
    (view, _), cid = _world(conn)
    _enable(conn, view, "gw", "gw__echo")
    _run({"point": cid}, _tools(), {"sync": cid})
    policy = resolve_run_policy(conn, {}, stub_labels=["stub-in-test"])
    token = _token(conn, view, test_config=policy)
    res = _run({"point": cid}, _tools(), {"open": "s", "token": token},
               {"call": "s", "tool": "gw__echo", "args": {"q": "x"}})
    assert res["out"][-1]["ok"] is True, res
    assert res["calls"] == 0
    assert _audit(conn)[-1]["stubbed"] == 1


def test_two_agent_views_widetheir_own_upstream_sessions(conn):
    (a, b), cid = _world(conn)
    for view in (a, b):
        _enable(conn, view, "gw", "gw__echo")
    ta, tb = _token(conn, a), _token(conn, b)
    res = _run({"point": cid}, _tools(), {"sync": cid}, {"open": "a", "token": ta}, {"open": "b", "token": tb},
               {"call": "a", "tool": "gw__echo", "args": {"q": "a"}}, {"call": "b", "tool": "gw__echo", "args": {"q": "b"}},
               {"call": "a", "tool": "gw__echo", "args": {"q": "a2"}})
    assert [r["ok"] for r in res["out"][-3:]] == [True, True, True], json.dumps(res)[:2500]
    assert res["calls"] == 3
    # The sync opened one, then one for each view; the second call of a view reuses its own.
    assert res["initializes"] == 3
    assert {x["agent_view_id"] for x in _audit(conn)} == {a, b}


def test_the_root_rules_of_the_schema_hold_through_the_real_dispatcher(conn):
    """Registration and dispatch use ONE converter path: an extra root field is refused whether the root says
    `additionalProperties: false` or says nothing; an open root is refused at the sync (SEC-9)."""
    (view, _), cid = _world(conn)
    _enable(conn, view, "gw", "gw__closed", "gw__plain", "gw__wide")
    token = _token(conn, view)
    closed = {"name": "closed", "description": "c", "inputSchema": {**SCHEMA, "additionalProperties": False}}
    plain = {"name": "plain", "description": "p", "inputSchema": SCHEMA}
    wide = {"name": "wide", "description": "w", "inputSchema": {**SCHEMA, "additionalProperties": True}}
    res = _run({"point": cid}, {"state": {"tools": [closed, plain, wide]}}, {"sync": cid}, {"open": "s", "token": token},
               {"call": "s", "tool": "gw__closed", "args": {"q": "1", "extra": 2}},
               {"call": "s", "tool": "gw__plain", "args": {"q": "1", "extra": 2}},
               {"call": "s", "tool": "gw__plain", "args": {"q": "1"}})
    assert res["out"][2]["skipped"] == [{"remoteName": "wide", "reason": "additionalProperties"}]
    for refused in res["out"][-3:-1]:
        assert (refused["ok"], refused["code"]) == (False, "invalid_arguments")
    assert res["out"][-1]["ok"] is True
    assert res["calls"] == 1


def test_a_revoked_allow_list_ends_an_open_session_at_once(conn):
    """The egress policy is read on every call, not at the registry build (SEC-9)."""
    (view, _), cid = _world(conn)
    _enable(conn, view, "gw", "gw__echo")
    token = _token(conn, view)
    res = _run({"point": cid}, _tools(), {"sync": cid}, {"open": "s", "token": token},
               {"call": "s", "tool": "gw__echo", "args": {"q": "1"}},
               {"sql": "DELETE FROM core_config_data WHERE path = 'mcp_gateway/network/allowed_private_hosts'"},
               {"call": "s", "tool": "gw__echo", "args": {"q": "2"}})
    assert res["out"][4]["ok"] is True
    assert res["out"][-1]["ok"] is False
    assert res["calls"] == 1
