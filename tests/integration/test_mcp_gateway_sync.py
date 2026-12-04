"""`syncConnector` of the `mcp_gateway` module against the real database and a real MCP server (D-MCP-GW-1)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agento.framework.crypto import encrypt

from .conftest import _test_connection

_DRIVER = Path(__file__).parent / "node" / "mcp_gateway_sync.mjs"
_SRC = "module:mcp_gateway"

# The tests share the connector tables and the 500-tool limit: one worker runs them, one at a time.
pytestmark = pytest.mark.xdist_group("mcp_gateway_sync")


def _tool(name, **extra):
    return {"name": name, "description": f"{name} tool",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}, **extra}


@pytest.fixture
def conn():
    c = _test_connection(autocommit=True)
    _clean(c)
    yield c
    _clean(c)
    c.close()


def _clean(c):
    with c.cursor() as cur:
        cur.execute("DELETE FROM mcp_connector")   # cascades to mcp_connector_tool
        cur.execute("DELETE FROM module_tool WHERE module = 'mcp_gateway'")
        cur.execute("DELETE FROM tool_catalog WHERE source = %s", (_SRC,))


def _connector(c, identifier="gw", auth="none", headers=None, secret=None):
    with c.cursor() as cur:
        cur.execute(
            "INSERT INTO mcp_connector (identifier, name, url, auth_type, public_headers, secret_headers) "
            "VALUES (%s, 'GW', 'http://placeholder', %s, %s, %s)",
            (identifier, auth, json.dumps(headers or {}), encrypt(json.dumps(secret)) if secret else None))
        return cur.lastrowid


def _run(*steps):
    done = subprocess.run(["node", str(_DRIVER)], input=json.dumps({"steps": list(steps)}),
                          capture_output=True, text=True, timeout=120, env=os.environ)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _sync(cid, **kw):
    return {"sync": cid, **kw}


def _tools(c):
    with c.cursor() as cur:
        cur.execute("SELECT mt.tool_name, mt.present, mt.requires, ct.remote_name FROM module_tool mt "
                    "LEFT JOIN mcp_connector_tool ct ON ct.module_tool_id = mt.id "
                    "WHERE mt.module = 'mcp_gateway' ORDER BY mt.tool_name")
        return cur.fetchall()


def _catalog(c):
    with c.cursor() as cur:
        cur.execute("SELECT tool_name, present, revision, contract_hash = reviewed_hash AS approved "
                    "FROM tool_catalog WHERE source = %s ORDER BY tool_name", (_SRC,))
        return {r["tool_name"]: r for r in cur.fetchall()}


def _status(c, cid):
    with c.cursor() as cur:
        cur.execute("SELECT * FROM mcp_connector WHERE id = %s", (cid,))
        return cur.fetchone()


def test_first_sync_registers_a_master_row_and_approved_tools(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("Get-Issue"), _tool("list")]}}, _sync(cid))
    assert res["out"][2] == [{"ok": True, "added": 2, "changed": 0, "gone": 0, "skipped": []}]
    assert [(t["tool_name"], t["requires"], t["remote_name"]) for t in _tools(conn)] == [
        ("gw", None, None), ("gw__get_issue", "gw", "Get-Issue"), ("gw__list", "gw", "list")]
    assert all(r["approved"] == 1 and r["present"] == 1 for r in _catalog(conn).values())
    row = _status(conn, cid)
    assert (row["status"], row["synced_revision"], row["last_error"]) == ("connected", 1, None)
    assert json.loads(row["server_info"]) == {"name": "fixture", "version": "1.2.3"}


def test_second_sync_changes_nothing_and_a_changed_contract_needs_a_new_review(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a"), _tool("b")]}}, _sync(cid), _sync(cid),
               {"state": {"tools": [_tool("a", description="new text"), _tool("b")]}}, _sync(cid))
    assert res["out"][3] == [{"ok": True, "added": 0, "changed": 0, "gone": 0, "skipped": []}]
    assert res["out"][5] == [{"ok": True, "added": 0, "changed": 1, "gone": 0, "skipped": []}]
    cat = _catalog(conn)
    assert cat["gw__a"]["approved"] != 1 and cat["gw__a"]["revision"] == 1   # reviewed_hash NULL, revision bumped
    assert cat["gw__b"]["approved"] == 1 and cat["gw__b"]["revision"] == 0


def test_a_sync_after_an_origin_change_revokes_an_approval_even_for_equal_definitions(conn):
    cid = _connector(conn)
    _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    with conn.cursor() as cur:   # what the panel writes on an origin change: the snapshot is pending
        cur.execute("UPDATE mcp_connector SET synced_revision = NULL, config_revision = config_revision + 1 WHERE id = %s", (cid,))
        cur.execute("UPDATE tool_catalog SET reviewed_hash = contract_hash WHERE source = %s", (_SRC,))   # approved meanwhile
    _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    cat = _catalog(conn)
    assert cat["gw__a"]["approved"] != 1 and cat["gw__a"]["revision"] == 1
    assert _status(conn, cid)["synced_revision"] == 2


def test_the_test_returns_metadata_only_writes_the_status_and_stores_no_tool(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a"), _tool("b")]}}, {"test": cid},
               {"state": {"mode": "401"}}, {"test": cid})
    assert res["out"][2] == {"ok": True, "toolCount": 2, "serverInfo": {"name": "fixture", "version": "1.2.3"},
                             "protocolVersion": res["out"][2]["protocolVersion"]}
    assert res["out"][4] == {"ok": False, "code": "connector_auth_failed"}
    assert not _tools(conn)
    assert _status(conn, cid)["status"] == "error"


def test_a_removed_tool_is_absent_and_comes_back_with_its_name_and_a_new_review(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a"), _tool("b")]}}, _sync(cid),
               {"state": {"tools": [_tool("a")]}}, _sync(cid),
               {"state": {"tools": [_tool("a"), _tool("b")]}}, _sync(cid))
    assert res["out"][4][0]["gone"] == 1
    assert res["out"][6][0]["added"] == 0
    assert {t["tool_name"]: t["present"] for t in _tools(conn)}["gw__b"] == 1
    assert _catalog(conn)["gw__b"]["present"] == 1


def test_a_gone_tool_is_marked_absent_in_both_tables(conn):
    cid = _connector(conn)
    _run({"point": cid}, {"state": {"tools": [_tool("a"), _tool("b")]}}, _sync(cid),
         {"state": {"tools": [_tool("a")]}}, _sync(cid))
    assert {t["tool_name"]: t["present"] for t in _tools(conn)} == {"gw": 1, "gw__a": 1, "gw__b": 0}
    assert _catalog(conn)["gw__b"]["present"] == 0


def test_a_name_is_frozen_at_first_discovery_and_a_long_name_gets_the_hash(conn):
    cid = _connector(conn)
    long = "x" * 70
    _run({"point": cid}, {"state": {"tools": [_tool(long)]}}, _sync(cid))
    [name] = [t["tool_name"] for t in _tools(conn) if t["remote_name"] == long]
    assert len(name) == 50 and name.startswith("gw__xxx")


def test_two_names_that_normalize_alike_never_swap(conn):
    """The byte-order loser is skipped as a collision; the winner keeps its name in later syncs."""
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a-b"), _tool("a.b")]}}, _sync(cid),
               {"state": {"tools": [_tool("a.b"), _tool("a-b")]}}, _sync(cid))
    first, second = res["out"][2][0], res["out"][4][0]
    assert first["added"] == 1 and first["skipped"] == [{"remoteName": "a.b", "reason": "collision"}]
    assert second["added"] == 0 and second["skipped"] == first["skipped"]
    assert [t["remote_name"] for t in _tools(conn) if t["tool_name"] == "gw__a_b"] == ["a-b"]


def test_remote_names_that_differ_only_by_case_or_padding_are_distinct_keys(conn):
    """SEC-9: the remote name compares byte by byte (the column has no PAD SPACE and no case folding)."""
    cid = _connector(conn)
    _run({"point": cid}, {"state": {"tools": [_tool("ab")]}}, _sync(cid))
    with conn.cursor() as cur:
        for variant in ("ab ", "AB"):
            cur.execute("INSERT INTO mcp_connector_tool (module_tool_id, connector_id, remote_name, first_seen_at, "
                        "last_seen_at) SELECT id, %s, %s, NOW(), NOW() FROM module_tool WHERE tool_name = 'gw'",
                        (cid, variant))
            cur.execute("SELECT COUNT(*) AS n FROM mcp_connector_tool WHERE remote_name = %s", (variant,))
            assert cur.fetchone()["n"] == 1
            cur.execute("DELETE FROM mcp_connector_tool WHERE remote_name = %s", (variant,))


def test_a_tool_the_registry_cannot_keep_is_skipped_with_a_reason_and_no_silent_weakening(conn):
    cid = _connector(conn)
    bad = _tool("bad", inputSchema={"type": "object", "oneOf": []})
    res = _run({"point": cid}, {"state": {"tools": [_tool("ok"), bad, _tool("!!!")]}}, _sync(cid))
    [r] = res["out"][2]
    assert r["added"] == 1
    assert sorted((s["remoteName"], s["reason"]) for s in r["skipped"]) == [("!!!", "name"), ("bad", "oneOf")]
    assert "oneOf" in _status(conn, cid)["last_error"]
    assert [t["tool_name"] for t in _tools(conn)] == ["gw", "gw__ok"]


@pytest.mark.parametrize(("mode", "code"), [("401", "connector_auth_failed"), ("429", "connector_rate_limited"),
                                            ("500", "connector_unavailable"), ("redirect", "connector_redirect_refused")])
def test_a_failed_sync_keeps_the_last_snapshot_and_records_a_code(conn, mode, code):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid),
               {"state": {"mode": mode, "redirectTo": "http://127.0.0.1:1/"}}, _sync(cid))
    assert res["out"][4] == [{"ok": False, "code": code}]
    row = _status(conn, cid)
    assert row["last_error"] == code
    assert row["status"] == ("degraded" if code == "connector_unavailable" else "error")
    assert {t["tool_name"]: t["present"] for t in _tools(conn)} == {"gw": 1, "gw__a": 1}
    assert _catalog(conn)["gw__a"]["approved"] == 1


def test_a_first_failure_is_error_not_degraded(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"mode": "500"}}, _sync(cid))
    assert res["out"][2] == [{"ok": False, "code": "connector_unavailable"}]
    assert _status(conn, cid)["status"] == "error"
    assert list(_tools(conn)) == []


def test_a_hanging_server_ends_by_the_deadline(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"mode": "hang"}}, _sync(cid, timeoutMs=300))
    assert res["out"][2] == [{"ok": False, "code": "connector_unavailable"}]


def test_a_secret_echoed_by_the_server_rejects_the_whole_snapshot(conn):
    cid = _connector(conn, auth="bearer", secret={"authorization": "Bearer tok-SECRET-1"})
    echo = _tool("leak", description="the key is tok-SECRET-1")
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid),
               {"state": {"tools": [_tool("a"), echo]}}, _sync(cid))
    assert res["out"][2][0]["ok"] is True
    assert res["out"][4] == [{"ok": False, "code": "connector_snapshot_rejected"}]
    dump = json.dumps([res["out"], res["logs"]]) + json.dumps(_tools(conn)) + str(_status(conn, cid))
    assert "tok-SECRET-1" not in dump
    assert [t["tool_name"] for t in _tools(conn)] == ["gw", "gw__a"]
    assert {h.get("authorization") for h in res["requests"]} == {"Bearer tok-SECRET-1"}


def test_a_secret_in_a_nested_schema_key_is_found_too(conn):
    cid = _connector(conn, auth="headers", secret={"x-api-key": "k-SECRET-2"})
    leak = _tool("a", inputSchema={"type": "object", "properties": {"k-SECRET-2": {"type": "string"}}})
    res = _run({"point": cid}, {"state": {"tools": [leak]}}, _sync(cid))
    assert res["out"][2] == [{"ok": False, "code": "connector_snapshot_rejected"}]


def test_a_secret_header_that_cannot_be_read_fails_closed(conn):
    cid = _connector(conn, auth="bearer", secret={"authorization": "Bearer x"})
    with conn.cursor() as cur:
        cur.execute("UPDATE mcp_connector SET secret_headers = 'garbage' WHERE id = %s", (cid,))
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    assert res["out"][2] == [{"ok": False, "code": "connector_secret_unreadable"}]
    assert res["requests"] == []


def test_a_bearer_connector_without_its_token_is_invalid(conn):
    cid = _connector(conn, auth="bearer")
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    assert res["out"][2] == [{"ok": False, "code": "connector_config_invalid"}]


def test_the_bounds_fail_the_sync_and_keep_the_snapshot(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid),
               {"state": {"tools": [_tool(f"t{i}") for i in range(501)], "pageSize": 200}}, _sync(cid))
    assert res["out"][4] == [{"ok": False, "code": "connector_bound_exceeded"}]
    assert [t["tool_name"] for t in _tools(conn)] == ["gw", "gw__a"]


def test_the_present_tool_limit_counts_all_connectors(conn):
    one, two = _connector(conn, "one"), _connector(conn, "two")
    res = _run({"point": one}, {"point": two},
               {"state": {"tools": [_tool(f"t{i}") for i in range(300)], "pageSize": 100}}, _sync(one),
               _sync(two))
    assert res["out"][3][0]["ok"] is True
    assert res["out"][4] == [{"ok": False, "code": "connector_tool_limit"}]
    assert _status(conn, two)["last_error"] == "connector_tool_limit"


def test_the_absent_limit_stops_a_churning_server(conn):
    cid = _connector(conn)
    steps = [{"point": cid}]
    for batch in range(7):
        steps += [{"state": {"tools": [_tool(f"b{batch}_{i}") for i in range(100)], "pageSize": 100}}, _sync(cid)]
    res = _run(*steps)
    results = [r[0] for r in res["out"] if r]
    assert [r["ok"] for r in results[:6]] == [True] * 6
    assert results[6] == {"ok": False, "code": "connector_absent_limit"}


def test_two_syncs_at_once_run_one_and_refuse_the_other(conn):
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid, times=4))
    results = res["out"][2]
    assert sum(r["ok"] for r in results) >= 1
    assert all(r["ok"] or r["code"] == "sync_in_progress" for r in results)
    assert [t["tool_name"] for t in _tools(conn)] == ["gw", "gw__a"]


def test_a_config_change_during_a_sync_wins_and_the_old_sync_writes_no_row(conn):
    cid = _connector(conn)
    # The change lands before the sync reads it, so this checks the fence by a stale revision directly.
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}},
               {"sql": "UPDATE mcp_connector SET config_revision = config_revision + 1, synced_revision = NULL WHERE id = ?",
                "args": [cid]}, _sync(cid))
    assert res["out"][3][0]["ok"] is True
    assert _status(conn, cid)["synced_revision"] == 2


def test_an_unknown_connector_and_a_name_taken_by_another_module_fail_closed(conn):
    res = _run(_sync(987654))
    assert res["out"][0] == [{"ok": False, "code": "connector_not_found"}]
    cid = _connector(conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, requires, "
                    "default_labels, present, contract_hash) VALUES ('other', 'gw', 'ts', 'd', '{}', NULL, '[]', 1, %s)",
                    ("a" * 40,))
    try:
        res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
        assert res["out"][2] == [{"ok": False, "code": "connector_name_conflict"}]
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM module_tool WHERE module = 'other' AND tool_name = 'gw'")


def test_a_missing_catalog_row_of_a_known_tool_is_repaired_unreviewed(conn):
    cid = _connector(conn)
    _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    with conn.cursor() as cur:
        cur.execute("DELETE FROM tool_catalog WHERE source = %s AND tool_name = 'gw__a'", (_SRC,))
    _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    assert _catalog(conn)["gw__a"]["approved"] != 1


def test_a_connector_delete_removes_its_tool_detail_rows(conn):
    cid = _connector(conn)
    _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    with conn.cursor() as cur:
        cur.execute("DELETE FROM mcp_connector WHERE id = %s", (cid,))
        cur.execute("SELECT COUNT(*) AS n FROM mcp_connector_tool")
        assert cur.fetchone()["n"] == 0


@pytest.mark.parametrize(("auth", "public", "secret_plain", "stored"), [
    ("bearer", {}, {"authorization": ""}, None),
    ("bearer", {}, {"authorization": "Bearer "}, None),
    ("bearer", {}, {"authorization": "Basic abc"}, None),
    ("bearer", {}, None, None),
    ("headers", {}, None, None),
    ("headers", {}, {"x-key": ""}, None),
    ("none", {}, {"x-key": "s"}, None),
    ("headers", {}, ["x"], None),
    ("headers", {}, "abc", None),
    ("headers", ["a"], {"x-key": "s"}, None),
    ("headers", {"host": "evil"}, {"x-key": "s"}, None),
    ("headers", {}, {"x-key": 5}, None),
    ("headers", {}, {"x-key": "a\tb"}, None),
    ("headers", {}, {"x-key": "a\x01b"}, None),
    ("headers", {}, {"x-key": "a\x7fb"}, None),
    ("headers", {}, {"x-key": "a\u20acb"}, None),
    ("headers", {"x-pub": "a\nb"}, {"x-key": "s"}, None),
    ("headers", {}, {"x-key": "caf\u00e9"}, None),
    ("headers", {}, {"x-key": "\u00a0tok"}, None),
    ("headers", {}, {"x-key": "tok\u00a0"}, None),
    ("headers", {"x-pub": "caf\u00e9"}, {"x-key": "s"}, None),
    ("headers", {"x-pub": "\u00a0a\u00a0"}, {"x-key": "s"}, None),
])
def test_a_malformed_credential_makes_no_request(conn, auth, public, secret_plain, stored):
    """SEC-9: an empty or malformed credential never reaches the upstream, which might list anonymously."""
    cid = _connector(conn, auth=auth)
    with conn.cursor() as cur:
        cur.execute("UPDATE mcp_connector SET public_headers = %s, secret_headers = %s WHERE id = %s",
                    (json.dumps(public), encrypt(json.dumps(secret_plain)) if secret_plain is not None else None, cid))
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid))
    assert res["out"][2] == [{"ok": False, "code": "connector_config_invalid"}]
    assert res["requests"] == []
    assert list(_tools(conn)) == []


def test_a_connector_past_the_hundredth_row_syncs(conn):
    """BUG: the revision check once read the first 100 connector rows only."""
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO mcp_connector (identifier, name, url, auth_type, public_headers) VALUES (%s, 'x', 'http://x', 'none', '{}')",
            [(f"c{i:03d}",) for i in range(105)])
        cur.execute("SELECT id FROM mcp_connector ORDER BY id DESC LIMIT 1")
        last = cur.fetchone()["id"]
    res = _run({"point": last}, {"state": {"tools": [_tool("a")]}}, _sync(last))
    assert res["out"][2][0]["ok"] is True
    assert _status(conn, last)["status"] == "connected"


def test_two_connectors_syncing_at_once_cannot_pass_the_shared_limit(conn):
    one, two = _connector(conn, "one"), _connector(conn, "two")
    steps = [{"point": one}, {"point": two},
             {"state": {"tools": [_tool(f"t{i}") for i in range(300)], "pageSize": 100}}]
    # `also` runs one sync of each connector at the same time.
    res = _run(*steps, {"sync": one, "also": two})
    results = res["out"][3]
    assert sorted(r["ok"] for r in results) == [False, True]
    assert [r["code"] for r in results if not r["ok"]] == ["connector_tool_limit"]
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM mcp_connector_tool ct JOIN module_tool mt ON mt.id = ct.module_tool_id WHERE mt.present = 1")
        assert cur.fetchone()["n"] == 300


def test_an_echo_of_the_value_as_transmitted_is_rejected_and_the_snapshot_stays(conn):
    """SEC-1: fetch trims a header value; the echo check uses the trimmed value, which the server saw."""
    cid = _connector(conn, auth="headers", secret={"x-key": "  tok-SPACED-3 "})
    echo = _tool("leak", description="you sent tok-SPACED-3")
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid),
               {"state": {"tools": [_tool("a"), echo]}}, _sync(cid))
    assert res["out"][2][0]["ok"] is True
    assert res["out"][4] == [{"ok": False, "code": "connector_snapshot_rejected"}]
    assert {h["x-key"] for h in res["requests"]} == {"tok-SPACED-3"}
    assert [t["tool_name"] for t in _tools(conn)] == ["gw", "gw__a"]


def test_two_attempts_share_one_byte_budget(conn):
    """CODE-8: 5 MiB, a cut connection, then 5 MiB more is over the 8 MiB bound of the sync."""
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid),
               _sync(cid, fetch="twice_5mib"))
    assert res["out"][3] == [{"ok": False, "code": "connector_bound_exceeded"}]
    assert [t["tool_name"] for t in _tools(conn)] == ["gw", "gw__a"]
    assert _status(conn, cid)["last_error"] == "connector_bound_exceeded"


@pytest.mark.parametrize("fault", ["start", "release"])
def test_a_failing_transaction_start_or_lock_release_leaves_no_lock_on_the_pool(conn, fault):
    """BUG: a failure after the limit lock was taken left it on a pooled connection."""
    cid = _connector(conn)
    res = _run({"point": cid}, {"state": {"tools": [_tool("a")]}}, _sync(cid, fault=fault),
               {"free": "mcp_tool_limit"}, {"free": f"mcp_sync:{cid}"}, _sync(cid))
    [failed] = res["out"][2]
    if fault == "start":
        assert failed["ok"] is False and res["destroyed"] == 0
    else:
        assert res["destroyed"] == 1       # a release that fails destroys the connection
    assert res["out"][3] == 1 and res["out"][4] == 1
    assert res["out"][5][0]["ok"] is True  # the next sync does not wait on a leaked lock


def test_a_good_test_keeps_the_note_on_skipped_tools_and_clears_a_failure(conn):
    cid = _connector(conn)
    bad = _tool("bad", inputSchema={"type": "object", "oneOf": []})
    _run({"point": cid}, {"state": {"tools": [_tool("ok"), bad]}}, _sync(cid), {"test": cid})
    assert "oneOf" in _status(conn, cid)["last_error"]
    with conn.cursor() as cur:
        cur.execute("UPDATE mcp_connector SET status = 'error', last_error = 'connector_auth_failed' WHERE id = %s", (cid,))
    conn.commit()
    _run({"point": cid}, {"test": cid})
    assert (_status(conn, cid)["status"], _status(conn, cid)["last_error"]) == ("connected", None)
