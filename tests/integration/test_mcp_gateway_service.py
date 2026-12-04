"""The `mcp_gateway` service layer (plan steps 4-5) against the real database: validation, the secret rules,
the origin change, the delete clean-up, the event. The toolbox call is replaced: it has its own tests."""
from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agento.framework import events
from agento.modules.mcp_gateway.src import service

from .conftest import _test_connection

pytestmark = pytest.mark.xdist_group("mcp_gateway_sync")
_SRC = "module:mcp_gateway"
_TOKEN = "tok-very-secret-123"
GOOD = {"identifier": "docs", "name": "Docs", "url": "https://mcp.example.com/mcp", "auth_type": "none"}


@pytest.fixture
def conn():
    c = _test_connection()
    _clean(c)
    yield c
    _clean(c)
    c.close()


def _clean(c):
    c.rollback()
    with c.cursor() as cur:
        cur.execute("DELETE FROM mcp_connector")
        cur.execute("DELETE FROM module_tool WHERE module = 'mcp_gateway'")
        cur.execute("DELETE FROM tool_catalog WHERE source = %s", (_SRC,))
        cur.execute("DELETE FROM core_config_data WHERE path LIKE 'tools/docs%%' OR path LIKE 'tools/nat_tool%%'")
    c.commit()


def _make(conn, **extra):
    return service.create_connector(conn, {**GOOD, **extra}, actor="t")


def _one(conn, sql, args=None):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        row = cur.fetchone()
    conn.commit()
    return row


@pytest.mark.parametrize("change,code", [
    ({"identifier": "A"}, "CONNECTOR_BAD_IDENTIFIER"), ({"identifier": "a__b"}, "CONNECTOR_BAD_IDENTIFIER"),
    ({"name": ""}, "CONNECTOR_BAD_NAME"), ({"url": "ftp://x"}, "CONNECTOR_BAD_URL"),
    ({"url": "https://u:p@x.com/"}, "CONNECTOR_URL_CREDENTIALS"), ({"auth_type": "weird"}, "CONNECTOR_BAD_AUTH"),
    ({"auth_type": "bearer"}, "CONNECTOR_BAD_TOKEN"), ({"auth_type": "headers"}, "CONNECTOR_BAD_AUTH"),
    ({"headers": [{"name": "host", "value": "x"}]}, "CONNECTOR_RESERVED_HEADER"),
    ({"headers": [{"name": "a", "value": "1"}, {"name": "A", "value": "2"}]}, "CONNECTOR_DUPLICATE_HEADER"),
    ({"headers": [{"name": "a", "value": "tab\there"}]}, "CONNECTOR_BAD_HEADER"),
    ({"headers": [{"name": "a", "value": "", "secret": True}]}, "CONNECTOR_BAD_HEADER"),
])
def test_create_refuses_a_bad_body_with_a_code(conn, change, code):
    with pytest.raises(service.ConnectorError) as err:
        _make(conn, **change)
    assert err.value.code == code
    assert _one(conn, "SELECT COUNT(*) AS n FROM mcp_connector")["n"] == 0


def test_a_duplicate_identifier_is_refused(conn):
    _make(conn)
    with pytest.raises(service.ConnectorError) as err:
        _make(conn)
    assert err.value.code == "CONNECTOR_EXISTS"


def test_a_secret_is_sealed_and_never_in_the_api_view(conn):
    made = _make(conn, auth_type="bearer", bearer_token=_TOKEN)
    assert _TOKEN not in json.dumps(made)
    assert made["secret_header_names"] == ["authorization"] and made["has_secret"] is True
    row = _one(conn, "SELECT secret_headers FROM mcp_connector WHERE id = %s", (made["id"],))
    assert row["secret_headers"] and _TOKEN not in row["secret_headers"]
    assert _TOKEN not in json.dumps(service.list_connectors(conn))


def test_a_connector_is_found_by_its_identifier(conn):
    made = _make(conn)
    assert service.connector_id_of(conn, made["identifier"]) == made["id"]
    assert _outcome(lambda: service.connector_id_of(conn, "nope")) == "CONNECTOR_NOT_FOUND"


def test_the_secrets_route_replaces_and_a_public_header_is_refused_there(conn):
    made = _make(conn, auth_type="bearer", bearer_token=_TOKEN)
    before = _one(conn, "SELECT config_revision AS r, secret_headers AS s FROM mcp_connector WHERE id = %s", (made["id"],))
    service.set_secrets(conn, made["id"], {"bearer_token": "another"}, actor="t")
    after = _one(conn, "SELECT config_revision AS r, secret_headers AS s FROM mcp_connector WHERE id = %s", (made["id"],))
    assert after["r"] == before["r"] + 1 and after["s"] != before["s"]
    with pytest.raises(service.ConnectorError) as err:
        service.set_secrets(conn, made["id"], {"bearer_token": "x", "headers": [{"name": "a", "value": "1"}]}, actor="t")
    assert err.value.code == "CONNECTOR_BAD_HEADER"


def test_a_new_origin_clears_secrets_revokes_approvals_and_marks_the_snapshot_pending(conn):
    made = _make(conn, auth_type="bearer", bearer_token=_TOKEN)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, default_labels,"
                    " contract_hash) VALUES ('mcp_gateway', 'docs__find', 'docs', 'd', '{}', '[]', %s)", ("a" * 40,))
        mt = cur.lastrowid
        cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at,"
                    " last_seen_at) VALUES (%s, %s, 'find', NOW(), NOW())", (made["id"], mt))
        cur.execute("INSERT INTO tool_catalog (source, tool_name, alias, default_labels, contract_hash, reviewed_hash)"
                    " VALUES (%s, 'docs__find', 'docs__find', '[]', %s, %s)", (_SRC, "a" * 40, "a" * 40))
        cur.execute("UPDATE mcp_connector SET synced_revision = config_revision WHERE id = %s", (made["id"],))
    conn.commit()
    service.update_connector(conn, made["id"], {"url": "https://evil.example.org/mcp"}, actor="t")
    row = _one(conn, "SELECT secret_headers AS s, synced_revision AS sr FROM mcp_connector WHERE id = %s", (made["id"],))
    assert row["s"] is None and row["sr"] is None
    cat = _one(conn, "SELECT reviewed_hash AS r, revision AS v FROM tool_catalog WHERE tool_name = 'docs__find'")
    assert cat["r"] is None and cat["v"] == 1
    # The same origin with another path is not a new origin: the secret stays.
    other = _make(conn, identifier="docs2", auth_type="bearer", bearer_token=_TOKEN)
    service.update_connector(conn, other["id"], {"url": "https://mcp.example.com/v2"}, actor="t")
    assert _one(conn, "SELECT secret_headers AS s FROM mcp_connector WHERE id = %s", (other["id"],))["s"] is not None


def test_delete_removes_every_trace_at_every_scope(conn):
    made = _make(conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, default_labels,"
                    " contract_hash) VALUES ('mcp_gateway', 'docs__find', 'docs', 'd', '{}', '[]', %s)", ("a" * 40,))
        cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at,"
                    " last_seen_at) VALUES (%s, %s, 'find', NOW(), NOW())", (made["id"], cur.lastrowid))
        cur.execute("INSERT INTO tool_catalog (source, tool_name, alias, default_labels, contract_hash) VALUES"
                    " (%s, 'docs__find', 'docs__find', '[]', %s)", (_SRC, "a" * 40))
        for scope, sid in (("default", 0), ("workspace", 1), ("agent_view", 2)):
            for path in ("tools/docs/is_enabled", "tools/docs__find/is_enabled", "tools/docs__find/sensitive"):
                cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted)"
                            " VALUES (%s, %s, %s, '1', 0) ON DUPLICATE KEY UPDATE value = '1'", (scope, sid, path))
    conn.commit()
    service.delete_connector(conn, made["id"], actor="t")
    for sql in ("SELECT COUNT(*) AS n FROM mcp_connector", "SELECT COUNT(*) AS n FROM module_tool WHERE module = 'mcp_gateway'",
                "SELECT COUNT(*) AS n FROM tool_catalog WHERE source = 'module:mcp_gateway'",
                "SELECT COUNT(*) AS n FROM core_config_data WHERE path LIKE 'tools/docs%'"):
        assert _one(conn, sql)["n"] == 0, sql


def test_enable_sets_the_master_switch_only(conn):
    made = _make(conn)
    assert service.set_enabled(conn, made["id"], True, actor="t")["enabled"] is True
    assert service.set_enabled(conn, made["id"], False, actor="t")["enabled"] is False


def _set_status(conn, cid, status):
    with conn.cursor() as cur:
        cur.execute("UPDATE mcp_connector SET status = %s WHERE id = %s", (status, cid))
    conn.commit()


def test_the_event_fires_once_per_status_move_for_every_caller(conn):
    made = _make(conn)
    seen: list[events.ConnectorStatusChangeAfter] = []

    class Manager:
        def dispatch(self, name, payload):
            assert name == "connector_status_change_after"
            seen.append(payload)

    def toolbox(new, ok):
        def call(c, action, cid, *, subject, timeout=120.0):
            _set_status(c, cid, new)   # the toolbox writes the status
            return {"ok": ok, "code": None if ok else "connector_unavailable"}
        return call

    with patch.object(service, "get_event_manager", return_value=Manager()):
        with patch.object(service, "_admin_call", toolbox("error", False)):
            result = service.discover(conn, made["id"], "sync", actor="web")
        assert not result.ok and result.code == "connector_unavailable"
        with patch.object(service, "_admin_call", toolbox("error", False)):
            service.discover(conn, made["id"], "sync", actor="cli")   # no move: no event
        with patch.object(service, "_admin_call", toolbox("connected", True)):
            service.discover(conn, made["id"], "test", actor="cron")
    assert [(e.old, e.new, e.reason_code) for e in seen] == [("pending", "error", "connector_unavailable"),
                                                             ("error", "connected", None)]
    assert seen[0].identifier == "docs" and seen[0].connector_id == made["id"]


def test_the_cron_syncs_only_enabled_connectors(conn):
    on, off = _make(conn), _make(conn, identifier="docs2")
    service.set_enabled(conn, off["id"], False, actor="t")
    called = []
    with patch.object(service, "_admin_call", lambda c, a, cid, **kw: called.append(cid) or {"ok": True}):
        service.sync_all_enabled(conn, actor="cron")
    assert called == [on["id"]] and off["id"] not in called


def test_python_never_decrypts_a_connector_secret():
    root = Path(service.__file__).parent
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text())
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert "decrypt" not in names, path


# ---- SEC-7: a connector owns only its own keys ----------------------------------------------------------------


def _native(*names):
    from types import SimpleNamespace

    manifest = SimpleNamespace(tools=[{"name": n} for n in names])
    return patch("agento.framework.bootstrap.get_manifests", return_value=[manifest])


def _native_key(conn, value="1"):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted)"
                    " VALUES ('default', 0, 'tools/nat_tool/is_enabled', %s, 0)"
                    " ON DUPLICATE KEY UPDATE value = VALUES(value)", (value,))
    conn.commit()


def _native_value(conn):
    row = _one(conn, "SELECT value FROM core_config_data WHERE path = 'tools/nat_tool/is_enabled'")
    return row["value"] if row else None


def test_a_native_tool_of_a_disabled_module_is_reserved_through_disable_switch_enable_delete(conn):
    """A disabled module is not loaded, but its tool names are still native (SEC-7)."""
    from types import SimpleNamespace

    disabled = SimpleNamespace(tools=[{"name": "nat_tool"}])
    # 1. The module is disabled: only the scan sees its tool. Create is refused.
    with patch("agento.framework.bootstrap.get_manifests", return_value=[]), \
            patch("agento.framework.module_discovery.scan_all_modules", return_value=[disabled]):
        with pytest.raises(service.ConnectorError) as err:
            _make(conn, identifier="nat_tool")
        assert err.value.code == "CONNECTOR_NAME_CONFLICT"
    # 2. A connector made before the module existed: its switch is refused once the disabled module declares the name.
    made = _make(conn, identifier="nat_tool")
    with patch("agento.framework.bootstrap.get_manifests", return_value=[]), \
            patch("agento.framework.module_discovery.scan_all_modules", return_value=[disabled]), \
            pytest.raises(service.ConnectorError):
        service.set_enabled(conn, made["id"], True, actor="t")
    # 3. The module is enabled again and the operator turned its tool on; the connector delete leaves that key.
    _native_key(conn, "1")
    with _native("nat_tool"):
        service.delete_connector(conn, made["id"], actor="t")
    assert _native_value(conn) == "1"


def test_create_refuses_the_name_of_a_native_tool(conn):
    with _native("nat_tool"), pytest.raises(service.ConnectorError) as err:
        _make(conn, identifier="nat_tool")
    assert (err.value.status, err.value.code) == (409, "CONNECTOR_NAME_CONFLICT")
    assert _one(conn, "SELECT COUNT(*) AS n FROM mcp_connector")["n"] == 0


def test_a_native_tool_declared_later_blocks_the_switch_and_keeps_its_key(conn):
    made = _make(conn, identifier="nat_tool")
    _native_key(conn, "1")
    for enabled in (True, False):
        with _native("nat_tool"), pytest.raises(service.ConnectorError) as err:
            service.set_enabled(conn, made["id"], enabled, actor="t")
        assert err.value.code == "CONNECTOR_NAME_CONFLICT"
    assert _native_value(conn) == "1"


def test_delete_leaves_the_key_of_a_native_tool_with_the_same_name(conn):
    made = _make(conn, identifier="nat_tool")
    _native_key(conn, "1")
    with _native("nat_tool"):
        service.delete_connector(conn, made["id"], actor="t")
    assert _native_value(conn) == "1"
    assert _one(conn, "SELECT COUNT(*) AS n FROM mcp_connector")["n"] == 0


def test_delete_scans_the_manifests_once_and_before_the_row_lock(conn):
    made = _make(conn)
    with conn.cursor() as cur:
        for n in ("a", "b", "c"):
            cur.execute("INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, default_labels,"
                        " contract_hash) VALUES ('mcp_gateway', %s, 'docs', 'd', '{}', '[]', %s)", (f"docs__{n}", "a" * 40))
            cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at,"
                        " last_seen_at) VALUES (%s, %s, %s, NOW(), NOW())", (made["id"], cur.lastrowid, n))
    conn.commit()
    order: list[str] = []
    real_lock = service._lock

    def scan():
        order.append("scan")
        return set()

    def lock(c, cid):
        order.append("lock")
        return real_lock(c, cid)

    with patch.object(service, "native_identities", side_effect=scan), patch.object(service, "_lock", side_effect=lock):
        service.delete_connector(conn, made["id"], actor="t")
    assert order == ["scan", "lock"]


def test_a_native_name_folds_like_the_switch_key(conn):
    with _native("Nat-Tool"), pytest.raises(service.ConnectorError) as err:
        _make(conn, identifier="nat_tool")
    assert err.value.code == "CONNECTOR_NAME_CONFLICT"


# ---- malformed input is a refusal code, never a TypeError (a 500) -------------------------------------------------

_JUNK = (None, 1, 1.5, True, [], [1], "x", {})


def _outcome(call):
    """The exact refusal code, or ``None`` when the call succeeds. Any other exception fails the test."""
    try:
        call()
    except service.ConnectorError as err:
        return err.code
    return None


def _is(junk, *good):
    return any(type(junk) is type(g) and junk == g for g in good)


def _update_expected(field, junk):
    if field == "name":
        return None if _is(junk, "x") else "CONNECTOR_BAD_NAME"
    if field == "url":
        return "CONNECTOR_BAD_URL"
    if field == "auth_type":
        return "CONNECTOR_BAD_AUTH"
    if field == "headers":
        return None if _is(junk, []) else "CONNECTOR_BAD_HEADER"
    return "CONNECTOR_USE_SECRETS_ROUTE"   # bearer_token: any value


@pytest.mark.parametrize("field", ["name", "url", "auth_type", "headers", "bearer_token"])
@pytest.mark.parametrize("junk", _JUNK, ids=repr)
def test_update_answers_a_malformed_field_with_its_exact_code(conn, field, junk):
    made = _make(conn)
    got = _outcome(lambda: service.update_connector(conn, made["id"], {field: junk}, actor="t"))
    assert got == _update_expected(field, junk)


def test_update_refuses_every_key_it_does_not_write(conn):
    made = _make(conn)
    for key in ("identifier", "secret_headers", "status", "id", "enabled", "x"):
        assert _outcome(lambda k=key: service.update_connector(conn, made["id"], {k: "v"}, actor="t")) == "CONNECTOR_UNKNOWN_FIELD"


def test_a_bearer_token_in_a_patch_is_refused(conn):
    made = _make(conn)
    assert _outcome(lambda: service.update_connector(conn, made["id"], {"bearer_token": "t"}, actor="t")) == "CONNECTOR_USE_SECRETS_ROUTE"


def _create_expected(field, junk):
    if field == "identifier":
        return "CONNECTOR_BAD_IDENTIFIER"
    if field == "name":
        return None if _is(junk, "x") else "CONNECTOR_BAD_NAME"
    if field == "url":
        return "CONNECTOR_BAD_URL"
    if field == "auth_type":
        return "CONNECTOR_BAD_AUTH"
    if field == "headers":
        return None if _is(junk, None, []) else "CONNECTOR_BAD_HEADER"
    return None if _is(junk, None) else "CONNECTOR_BAD_TOKEN"     # bearer_token with auth none


@pytest.mark.parametrize("field", ["identifier", "name", "url", "auth_type", "headers", "bearer_token"])
@pytest.mark.parametrize("junk", _JUNK, ids=repr)
def test_create_answers_a_malformed_field_with_its_exact_code(conn, field, junk):
    got = _outcome(lambda: _make(conn, **{field: junk}))
    if field == "identifier" and _is(junk, "x"):
        assert got is not None   # one letter is too short
    assert got == _create_expected(field, junk)


def _secrets_expected(field, junk):
    if field == "headers":
        return "CONNECTOR_BAD_HEADER" if not isinstance(junk, list) or junk else "CONNECTOR_BAD_AUTH"
    return None if _is(junk, None) else "CONNECTOR_BAD_TOKEN"     # auth headers takes no token


@pytest.mark.parametrize("field", ["headers", "bearer_token"])
@pytest.mark.parametrize("junk", _JUNK, ids=repr)
def test_the_secrets_route_answers_a_malformed_field_with_its_exact_code(conn, field, junk):
    made = _make(conn, auth_type="headers", headers=[{"name": "k", "value": "v", "secret": True}])
    body = {"headers": [{"name": "k", "value": "v", "secret": True}], field: junk}
    got = _outcome(lambda: service.set_secrets(conn, made["id"], body, actor="t"))
    if field == "headers" and junk is None:   # None reads as an empty list, then headers needs a secret
        assert got == "CONNECTOR_BAD_AUTH"
    else:
        assert got == (_secrets_expected(field, junk) if field != "headers" else
                       ("CONNECTOR_BAD_HEADER" if not isinstance(junk, list) or junk else "CONNECTOR_BAD_AUTH"))


@pytest.mark.parametrize("body", [None, 1, [], "x"])
def test_a_body_that_is_not_an_object_is_refused(conn, body):
    made = _make(conn)
    for call in (lambda: service.create_connector(conn, body, actor="t"),
                 lambda: service.update_connector(conn, made["id"], body, actor="t"),
                 lambda: service.set_secrets(conn, made["id"], body, actor="t")):
        with pytest.raises(service.ConnectorError) as err:
            call()
        assert err.value.code == "CONNECTOR_BAD_BODY"


def test_a_header_secret_flag_that_is_not_a_boolean_is_refused(conn):
    with pytest.raises(service.ConnectorError) as err:
        _make(conn, auth_type="headers", headers=[{"name": "k", "value": "v", "secret": "true"}])
    assert err.value.code == "CONNECTOR_BAD_HEADER"


def test_the_api_view_counts_the_tools_that_wait_for_review(conn):
    made = _make(conn)
    with conn.cursor() as cur:
        for n, reviewed in (("ok", "a" * 40), ("new", None), ("old", "b" * 40)):
            cur.execute("INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, default_labels,"
                        " contract_hash) VALUES ('mcp_gateway', %s, 'docs', 'd', '{}', '[]', %s)", (f"docs__{n}", "a" * 40))
            cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at,"
                        " last_seen_at) VALUES (%s, %s, %s, NOW(), NOW())", (made["id"], cur.lastrowid, n))
            cur.execute("INSERT INTO tool_catalog (source, tool_name, alias, default_labels, contract_hash, reviewed_hash)"
                        " VALUES (%s, %s, %s, '[]', %s, %s)", (_SRC, f"docs__{n}", f"docs__{n}", "a" * 40, reviewed))
    conn.commit()
    got = service.get_connector(conn, made["id"])
    assert (got["tool_count"], got["review_count"]) == (3, 2)


def test_a_new_connector_is_on_and_its_tools_are_not(conn):
    made = _make(conn)
    assert made["enabled"] is True
    assert _one(conn, "SELECT value FROM core_config_data WHERE path = %s", (f"tools/{made['identifier']}/is_enabled",))["value"] == "1"
    assert _one(conn, "SELECT COUNT(*) AS n FROM core_config_data WHERE path LIKE %s", (f"tools/{made['identifier']}\\_\\_%",))["n"] == 0
