from __future__ import annotations

import contextlib
import re
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from agento.framework import config_test, config_write, tool_catalog
from agento.framework.access import accounts, acl, sessions
from agento.framework.admin import data
from agento.web import admin_api, api, toolbox_client

from .conftest import TOKEN, panel_headers, sign_in_as

ADMIN = accounts.User(id=1, username="root", role="admin", is_active=True)
USER = accounts.User(id=2, username="alice", role="user", is_active=True)
SUPPORT_USER = accounts.User(id=3, username="sam", role="support", is_active=True)
ADMIN_ACTOR = (ADMIN.id, "admin", "sid")  # the session of the request (conftest a_session)
COOKIES = {"__Host-agento-session": TOKEN}


def _call(web, method, path, body=None):
    headers = panel_headers(**{"X-CSRF-Token": sessions.csrf_token(TOKEN)})
    return httpx.request(method, f"{web}{path}", cookies=COOKIES, headers=headers,
                         **({"json": body} if body is not None else {}))


ADMIN_ROUTES = [r for r in api.ROUTES if r.pattern.pattern.startswith("^/api/admin/")]


def _path(route):
    # A sample each group accepts: a role code starts with a letter, an id is digits.
    return re.sub(r"\(\?P<\w+>([^)]*)\)", lambda m: "support" if m[1].startswith("[a-z]") else "7",
                  route.pattern.pattern.strip("^$"))


def test_admin_routes_exist():
    assert {r.method for r in ADMIN_ROUTES} == {"GET", "POST", "PATCH", "DELETE", "PUT"}


def test_every_admin_route_names_core_leaves():
    """An /api/admin route names a core leaf, never "self": the admin screens are leaves only.
    (Every route has a valid acl: test_routes_registry.test_every_composed_route_has_a_valid_acl.)"""
    for route in ADMIN_ROUTES:
        leaves = (route.acl,) if isinstance(route.acl, str) else route.acl
        assert leaves and set(leaves) <= acl.core().resources, route.pattern.pattern
    # The leaf check runs in the session branch of server._run only.
    assert all(r.auth == "session" for r in api.ROUTES if r.acl != "anonymous")


def test_a_self_route_needs_a_session_and_no_leaf(web, monkeypatch):
    sign_in_as(monkeypatch, USER)
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: [])
    monkeypatch.setattr(accounts, "visible_agent_views", lambda conn, user: [])
    assert _call(web, "GET", "/api/agent-views").status_code == 200
    monkeypatch.setattr(sessions, "lookup_session", lambda conn, t: None)
    assert _call(web, "GET", "/api/agent-views").status_code == 401


def test_a_role_reaches_exactly_the_routes_of_its_leaves(web, monkeypatch):
    sign_in_as(monkeypatch, SUPPORT_USER)
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: ["admin.jobs"] if role == "support" else [])
    monkeypatch.setattr(data, "get_jobs", lambda conn, status=None, strict=False: [])
    assert _call(web, "GET", "/api/admin/jobs").status_code == 200
    assert _call(web, "GET", "/api/admin/users").status_code == 403
    monkeypatch.setattr(data, "get_workspaces", lambda conn: [])
    monkeypatch.setattr(data, "get_agent_views", lambda conn: [])
    assert _call(web, "GET", "/api/admin/scopes").status_code == 200  # any admin leaf opens it


@pytest.mark.parametrize("leaf", ["admin.users", "admin.users.create", "admin.users.edit"])
def test_a_users_leaf_reads_the_role_labels_but_not_a_role(web, monkeypatch, leaf):
    sign_in_as(monkeypatch, SUPPORT_USER)
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: [leaf] if role == "support" else [])
    monkeypatch.setattr(accounts, "list_roles", lambda conn: [])
    assert _call(web, "GET", "/api/admin/roles").status_code == 200
    assert _call(web, "GET", "/api/admin/roles/support").status_code == 403


@pytest.mark.parametrize("route", ADMIN_ROUTES, ids=lambda r: f"{r.method} {r.pattern.pattern}")
def test_user_role_gets_403_on_every_admin_route(web, monkeypatch, route):
    sign_in_as(monkeypatch, USER)
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: ["miniapps"])
    for name in ("create_user", "update_user", "set_role", "set_active", "set_password", "add_grant", "remove_grant",
                 "list_users", "list_grants", "list_roles", "role_scopes", "create_role", "rename_role", "delete_role",
                 "set_role_grants"):
        monkeypatch.setattr(accounts, name, MagicMock(side_effect=AssertionError("must not be called")))
    monkeypatch.setattr(config_write, "save_config", MagicMock(side_effect=AssertionError("must not be called")))
    for name in [n for n in vars(data) if n.startswith(("get_", "do_", "delete_"))]:
        monkeypatch.setattr(data, name, MagicMock(side_effect=AssertionError("must not be called")))
    assert _call(web, route.method, _path(route), {} if route.json_body else None).status_code == 403


def test_admin_user_management(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    created = accounts.User(id=9, username="bob", role="user", is_active=True)
    create = MagicMock(return_value=created)
    update = MagicMock(return_value=(False, True, USER))
    monkeypatch.setattr(accounts, "create_user", create)
    monkeypatch.setattr(accounts, "update_user", update)
    monkeypatch.setattr(accounts, "get_user", lambda conn, uid: created)
    monkeypatch.setattr(accounts, "list_users", lambda conn: [ADMIN, created])
    r = _call(web, "POST", "/api/admin/users", {"username": "bob", "role": "user", "password": "correct horse battery"})
    assert r.status_code == 201 and r.json()["username"] == "bob"
    assert create.call_args.kwargs["actor"] == ADMIN_ACTOR
    patch = {"role": "admin", "password": "x" * 12, "username": "bob@example.com", "current_password": "mine"}
    monkeypatch.setattr(accounts, "get_user", MagicMock(side_effect=AssertionError("no read after the commit")))
    answer = _call(web, "PATCH", "/api/admin/users/9", patch)
    assert answer.status_code == 200 and answer.json()["signed_out"] is True  # the panel says so only then
    assert answer.json()["username"] == USER.username  # the row the write returned
    assert update.call_count == 1  # every field in one service call: one transaction
    called = dict(update.call_args.kwargs)
    assert callable(called.pop("after_commit"))  # the audit lines, written right after the commit
    assert called == {"role": "admin", "active": None, "password": "x" * 12,
                      "username": "bob@example.com", "current_password": "mine", "actor": ADMIN_ACTOR}
    from agento.framework.access import account_flows

    monkeypatch.setattr(account_flows, "reset_flags", lambda conn, users: {ADMIN.id: True})
    listed = _call(web, "GET", "/api/admin/users").json()
    assert [u["username"] for u in listed] == ["root", "bob"]
    assert [u["can_reset"] for u in listed] == [True, False]  # the server's answer; an unknown id is False


def test_admin_write_refused_by_the_service_is_403(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(accounts, "update_user", MagicMock(side_effect=accounts.AccessError("not allowed")))
    assert _call(web, "PATCH", "/api/admin/users/9", {"role": "user"}).status_code == 403


WRONG = accounts.AccessError("the current password is wrong", code="PASSWORD_WRONG")


def test_a_wrong_own_password_is_400_and_throttled(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(accounts, "update_user", MagicMock(side_effect=WRONG))
    for _ in range(api.CONFIRM_THROTTLE.LIMIT):
        r = _call(web, "PATCH", "/api/admin/users/9", {"password": "x" * 12})
        assert (r.status_code, r.json()["code"]) == (400, "PASSWORD_WRONG")
    r = _call(web, "PATCH", "/api/admin/users/9", {"password": "x" * 12, "current_password": "right"})
    assert (r.status_code, r.json()["code"]) == (429, "AUTH_THROTTLED")


def test_a_list_patch_neither_counts_nor_clears_the_confirmation_budget(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(accounts, "update_user", MagicMock(side_effect=WRONG))
    for _ in range(api.CONFIRM_THROTTLE.LIMIT - 1):
        _call(web, "PATCH", "/api/admin/users/9", {"username": "a@example.com", "current_password": "no"})
    monkeypatch.setattr(accounts, "update_user", MagicMock(return_value=(False, False, USER)))
    for body in ({"role": "user"}, {"is_active": True}):
        assert _call(web, "PATCH", "/api/admin/users/9", body).status_code == 200
    assert api.CONFIRM_THROTTLE.attempt("password:1")  # one left: the list PATCHes did not clear it
    assert not api.CONFIRM_THROTTLE.attempt("password:1")


@pytest.mark.parametrize("body", [{"username": 7}, {"current_password": None, "role": "user"}, {"password": []}])
def test_admin_patch_refuses_a_field_of_the_wrong_type(web, monkeypatch, body):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(accounts, "update_user", MagicMock(side_effect=AssertionError("must not be called")))
    r = _call(web, "PATCH", "/api/admin/users/9", body)
    assert (r.status_code, r.json()["code"]) == (400, "INVALID_REQUEST")


SUPPORT = {"code": "support", "label": "Support", "builtin": False, "users": 0, "scopes": 1}


def _roles(monkeypatch, *rows):
    monkeypatch.setattr(accounts, "list_roles", lambda conn: list(rows))


def test_admin_roles_list_detail_and_writes(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    assert _call(web, "GET", "/api/admin/roles").json() == [SUPPORT]
    scopes = [{"workspace_id": None, "agent_view_id": 3, "tools": 2, "operations": 1}]
    monkeypatch.setattr(accounts, "role_scopes", lambda conn, code: scopes if code == "support" else [])
    assert _call(web, "GET", "/api/admin/roles/support").json() == {**SUPPORT, "scopes": scopes}
    assert _call(web, "GET", "/api/admin/roles/nobody").status_code == 404
    create = MagicMock(return_value={**SUPPORT, "scopes": 0})
    monkeypatch.setattr(accounts, "create_role", create)
    r = _call(web, "POST", "/api/admin/roles", {"code": "support", "label": "Support"})
    assert r.status_code == 201 and r.json()["code"] == "support"
    assert create.call_args.args[1:] == ("support", "Support") and create.call_args.kwargs == {"actor": ADMIN_ACTOR}
    rename = MagicMock()
    monkeypatch.setattr(accounts, "rename_role", rename)
    assert _call(web, "PATCH", "/api/admin/roles/support", {"label": "Support"}).json() == SUPPORT
    assert rename.call_args.args[1:] == ("support", "Support")
    assert _call(web, "PATCH", "/api/admin/roles/support", {}).status_code == 400
    delete = MagicMock()
    monkeypatch.setattr(accounts, "delete_role", delete)
    assert _call(web, "DELETE", "/api/admin/roles/support").status_code == 204
    assert delete.call_args.args[1] == "support"


@pytest.mark.parametrize("method,path,body,fn,refusal,status", [
    ("POST", "/api/admin/roles", {"code": "Bad", "label": "x"}, "create_role",
     "code must match ^[a-z][a-z0-9_]{1,15}$", 400),
    ("POST", "/api/admin/roles", {"code": "support", "label": "x"}, "create_role",
     "a role with this code already exists", 400),
    ("PATCH", "/api/admin/roles/nobody", {"label": "x"}, "rename_role", "role not found", 404),
    ("DELETE", "/api/admin/roles/user", None, "delete_role", "a built-in role cannot be deleted", 400),
    ("DELETE", "/api/admin/roles/support", None, "delete_role", "3 users have this role", 400),
    ("DELETE", "/api/admin/roles/support", None, "delete_role", "not allowed", 403),
])
def test_admin_role_refusals_name_the_reason(web, monkeypatch, method, path, body, fn, refusal, status):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(accounts, fn, MagicMock(side_effect=accounts.AccessError(refusal)))
    r = _call(web, method, path, body)
    assert r.status_code == status
    assert r.json()["error"] == ("forbidden" if status == 403 else refusal)


def test_role_routes_refuse_a_code_outside_the_grammar(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    for path in ("/api/admin/roles/Support", "/api/admin/roles/s", "/api/admin/roles/" + "a" * 17):
        assert _call(web, "GET", path).status_code == 404


def test_role_resources_tree_at_an_agent_view(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT, {**SUPPORT, "code": "admin", "label": "Administrator", "builtin": True})
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    monkeypatch.setattr(accounts, "grantable_operations",
                        lambda: {"artifact.launch": "Launch a miniapp", "conversation.run_details": "Run details"})
    states = MagicMock(return_value=[("jira", [
        data.EnablementItem("jira_add_comment", "tools/jira_add_comment/is_enabled", True, False),
        data.EnablementItem("jira_get_issue", "tools/jira_get_issue/is_enabled", False, False),
        data.EnablementItem("jira_sub", "tools/jira_sub/is_enabled", True, False, blocked_by="jira_master")])])
    monkeypatch.setattr(data, "get_tool_states", states)
    conn = MagicMock(name="conn")
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = {"workspace_id": 4}
    cur.fetchall.return_value = [
        {"grant_kind": "tool", "name": "jira_add_comment", "agent_view_id": 3},
        {"grant_kind": "tool", "name": "jira_get_issue", "agent_view_id": None},
        {"grant_kind": "operation", "name": "artifact.launch", "agent_view_id": None},
    ]
    from agento.web import server
    monkeypatch.setattr(server, "connect", lambda: conn)
    body = _call(web, "GET", "/api/admin/roles/support/resources?scope=agent_view&scope_id=3").json()
    assert states.call_args.args[1:] == ("agent_view", 3)
    assert cur.execute.call_args.args[1] == ("support", 3, 4)  # the view's own rows and its workspace's
    assert body == {
        "operations": [
            {"id": "artifact.launch", "title": "Launch a miniapp", "namespace": "panel", "granted": False,
             "inherited": True, "builtin": False},
            {"id": "conversation.run_details", "title": "Run details", "namespace": "conversation",
             "granted": False, "inherited": False, "builtin": False},
        ],
        "toolsets": [{"toolset": "jira", "tools": [
            {"name": "jira_add_comment", "enabled": True, "granted": True, "inherited": False},
            {"name": "jira_get_issue", "enabled": False, "granted": False, "inherited": True},
            {"name": "jira_sub", "enabled": False, "granted": False, "inherited": False},
        ]}],
    }
    admin_ops = _call(web, "GET", "/api/admin/roles/admin/resources?scope=workspace&scope_id=4").json()["operations"]
    assert [(o["id"], o["builtin"]) for o in admin_ops] == [("artifact.launch", False),
                                                           ("conversation.run_details", True)]


@pytest.mark.parametrize("query,status", [
    ("", 400), ("?scope=default", 400), ("?scope=agent_view", 400), ("?scope=agent_view&scope_id=x", 400),
])
def test_role_resources_need_a_grant_scope(web, monkeypatch, query, status):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    assert _call(web, "GET", f"/api/admin/roles/support/resources{query}").status_code == status


def test_role_resources_of_an_unknown_role_or_scope_are_404(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: False)
    assert _call(web, "GET", "/api/admin/roles/nobody/resources?scope=workspace&scope_id=1").status_code == 404
    assert _call(web, "GET", "/api/admin/roles/support/resources?scope=workspace&scope_id=1").status_code == 404
    assert _call(web, "PUT", "/api/admin/roles/support/resources",
                 {"scope": "workspace", "scope_id": 1, "tools": [], "operations": []}).status_code == 404


def test_put_role_resources_replaces_one_scope(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    put = MagicMock(return_value={"added": 2, "removed": 1})
    monkeypatch.setattr(accounts, "set_role_grants", put)
    r = _call(web, "PUT", "/api/admin/roles/support/resources",
              {"scope": "agent_view", "scope_id": 3, "tools": ["jira_add_comment"], "operations": ["artifact.launch"]})
    assert r.status_code == 200 and r.json() == {"added": 2, "removed": 1}
    assert put.call_args.args[1:] == ("support",)
    assert put.call_args.kwargs == {"agent_view_id": 3, "tools": ["jira_add_comment"],
                                    "operations": ["artifact.launch"], "actor": ADMIN_ACTOR}
    monkeypatch.setattr(accounts, "set_role_grants",
                        MagicMock(side_effect=accounts.AccessError("no module declares tool 'x'")))
    r = _call(web, "PUT", "/api/admin/roles/support/resources",
              {"scope": "workspace", "scope_id": 3, "tools": ["x"], "operations": []})
    assert r.status_code == 400 and r.json()["error"] == "no module declares tool 'x'"
    assert _call(web, "PUT", "/api/admin/roles/support/resources",
                 {"scope": "default", "tools": [], "operations": []}).status_code == 400


def test_role_resources_global_scope_is_the_admin_panel(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    held = accounts.held_admin
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: ["admin.jobs"] if role == "support" else held(conn, role))
    tree = _call(web, "GET", "/api/admin/roles/support/resources?scope=global").json()
    assert list(tree) == ["admin"]
    assert [s["screen"] for s in tree["admin"]] == [title for title, _ in acl.registry().screens]
    namespaces = {s["leaves"][0]["id"]: s["namespace"] for s in tree["admin"]}
    assert namespaces["admin.dashboard"] == "panel"
    assert namespaces["scheduler.own"] == "scheduler"
    leaves = {leaf["id"]: leaf for s in tree["admin"] for leaf in s["leaves"]}
    assert set(leaves) == acl.registry().resources
    assert [k for k, v in leaves.items() if v["granted"]] == ["admin.jobs"]
    assert not any(v["builtin"] for v in leaves.values())
    put = MagicMock(return_value={"added": 1, "removed": 0})
    monkeypatch.setattr(accounts, "set_role_grants", put)
    r = _call(web, "PUT", "/api/admin/roles/support/resources", {"scope": "global", "admin": ["admin.users"]})
    assert r.status_code == 200
    assert put.call_args.kwargs == {"tools": [], "operations": ["admin.users"], "actor": ADMIN_ACTOR}


def test_the_raw_grants_api_is_gone(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    assert not [r for r in api.ROUTES if "/api/admin/grants" in r.pattern.pattern]
    assert _call(web, "GET", "/api/admin/grants").status_code == 404


def test_admin_config_uses_the_web_form(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    save = MagicMock(return_value=(False, [("agent_view/provider", "openai")]))
    monkeypatch.setattr(config_write, "save_config", save)
    r = _call(web, "PUT", "/api/admin/config", {"path": "web/launch/max_concurrent", "value": "3",
                                                "scope": "workspace", "scope_id": 2})
    assert r.status_code == 200 and r.json() == {"path": "web/launch/max_concurrent", "reset": ["agent_view/provider"]}
    assert save.call_args.kwargs == {"scope": "workspace", "scope_id": 2, "allow_secret": False, "actor": ADMIN_ACTOR}


def test_admin_config_refusal_text_reaches_the_admin(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(config_write, "save_config",
                        MagicMock(side_effect=config_write.ConfigWriteError("set this field with bin/agento config:set")))
    r = _call(web, "PUT", "/api/admin/config", {"path": "jira/jira_token", "value": "x"})
    assert r.status_code == 400 and "config:set" in r.json()["error"]


def test_agent_views_lists_only_visible(web, monkeypatch):
    sign_in_as(monkeypatch, USER)
    monkeypatch.setattr(accounts, "visible_agent_views",
                        lambda conn, user: [{"id": 3, "code": "dev", "label": "Dev", "workspace_id": 1}])
    assert _call(web, "GET", "/api/agent-views").json() == [{"id": 3, "code": "dev", "label": "Dev", "workspace_id": 1}]


def test_invoke_in_an_unreachable_view_is_404(web, monkeypatch):
    sign_in_as(monkeypatch, USER)
    monkeypatch.setattr(accounts, "can_reach", lambda conn, user, **kw: False)
    monkeypatch.setattr(toolbox_client, "invoke_tool", MagicMock(side_effect=AssertionError("must not be called")))
    r = _call(web, "POST", "/api/tools/versioned_artifact_get_current:invoke", {"agent_view_id": 3, "arguments": {}})
    assert r.status_code == 404


def test_invoke_needs_exactly_one_scope(web, monkeypatch):
    sign_in_as(monkeypatch, USER)
    for body in ({"arguments": {}}, {"agent_view_id": 3, "workspace_id": 1}):
        assert _call(web, "POST", "/api/tools/t:invoke", body).status_code == 400


def test_invoke_passes_the_toolbox_answer_through(web, monkeypatch):
    """admin + grant + is_enabled=0: the toolbox dispatcher answers not_found and web relays it."""
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(accounts, "can_reach", lambda conn, user, **kw: True)
    body = {"ok": False, "error": {"code": "not_found", "message": "tool not found"}, "execution_id": "e"}
    invoke = MagicMock(return_value=toolbox_client.InvokeResult(404, body))
    monkeypatch.setattr(toolbox_client, "invoke_tool", invoke)
    r = _call(web, "POST", "/api/tools/versioned_artifact_get_current:invoke", {"workspace_id": 1, "arguments": {"a": 1}})
    assert (r.status_code, r.json()) == (404, body)
    assert invoke.call_args.args[2:] == ("versioned_artifact_get_current", {"a": 1})
    assert invoke.call_args.kwargs == {"workspace_id": 1, "agent_view_id": None}


# --- /api/admin/* reads (the admin TUI's screens) ---------------------------------------

T = datetime(2026, 10, 2, 12, 0, 0)


def test_scope_id_that_does_not_exist_is_404(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: False)
    monkeypatch.setattr(config_write, "save_config", MagicMock(side_effect=AssertionError("must not be called")))
    r = _call(web, "PUT", "/api/admin/config", {"path": "a/b", "value": "1", "scope": "agent_view", "scope_id": 9})
    assert r.status_code == 404


@pytest.mark.parametrize(("scope", "scope_id"), [("global", "1"), ("workspace", "0"), ("agent_view", "x"),
                                                 ("agent_view", "")])
def test_bad_scope_in_the_query_is_400(web, monkeypatch, scope, scope_id):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_tool_states", MagicMock(side_effect=AssertionError("must not be called")))
    assert _call(web, "GET", f"/api/admin/tools?scope={scope}&scope_id={scope_id}").status_code == 400


def test_scopes(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_workspaces", lambda conn: [{"id": 1, "code": "ws", "label": "WS", "is_active": 1}])
    monkeypatch.setattr(data, "get_agent_views", lambda conn: [
        {"id": 3, "code": "dev", "label": "Dev", "workspace_id": 1, "is_active": 0}])
    assert _call(web, "GET", "/api/admin/scopes").json() == {
        "workspaces": [{"id": 1, "code": "ws", "label": "WS", "is_active": True}],
        "agent_views": [{"id": 3, "code": "dev", "label": "Dev", "workspace_id": 1, "is_active": False}],
    }


def test_dashboard_sends_no_error_message(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_dashboard_data", lambda conn: data.DashboardData(
        version="0.17.0", python_version="3.12.1", db_connected=True, module_count=12, running_jobs=2,
        recent_jobs=[{"id": 5, "type": "todo", "status": "RUNNING", "reference_id": "AI-1", "created_at": T,
                      "finished_at": None, "agent_view_code": "dev", "prompt": "secret work"}],
        tokens=[{"id": 1, "scope": "claude", "label": "main", "status": "error", "error_msg": "sk-live-123 leaked",
                 "error_source": "auto", "used_at": T, "expires_at": None, "enabled": True}],
        agent_views=[{"id": 3, "code": "dev", "label": "Dev", "workspace_id": 1}],
    ))
    body = _call(web, "GET", "/api/admin/dashboard").json()
    assert "sk-live-123" not in str(body)
    assert body == {
        "version": "0.17.0", "python_version": "3.12.1", "db_connected": True, "module_count": 12,
        "running_jobs": 2,
        "recent_jobs": [{"id": 5, "type": "todo", "status": "RUNNING", "reference_id": "AI-1",
                         "agent_view_code": "dev", "created_at": "2026-10-02T12:00:00Z", "finished_at": None}],
        "credentials": [{"id": 1, "scope": "claude", "label": "main", "status": "error", "enabled": True,
                         "error_source": "auto", "used_at": "2026-10-02T12:00:00Z",
                         "expires_at": None}],
        "agent_views": [{"id": 3, "code": "dev", "label": "Dev", "workspace_id": 1}],
    }


JOB_ROW = {"id": 5, "type": "todo", "status": "FAILED", "source": "jira", "reference_id": "AI-1",
           "agent_type": "claude", "created_at": T, "started_at": T, "finished_at": T, "input_tokens": 10,
           "output_tokens": 20, "error_class": "Boom", "error_message": "x" * 600, "agent_view_code": "dev"}


def test_jobs_filters_by_status_strictly(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    get_jobs = MagicMock(return_value=[JOB_ROW])
    monkeypatch.setattr(data, "get_jobs", get_jobs)
    body = _call(web, "GET", "/api/admin/jobs?status=FAILED").json()
    assert get_jobs.call_args.kwargs == {"status": "FAILED", "strict": True}
    assert body == [{"id": 5, "type": "todo", "status": "FAILED", "source": "jira", "reference_id": "AI-1",
                     "agent_type": "claude", "agent_view_code": "dev", "created_at": "2026-10-02T12:00:00Z",
                     "started_at": "2026-10-02T12:00:00Z", "finished_at": "2026-10-02T12:00:00Z",
                     "input_tokens": 10, "output_tokens": 20, "error_class": "Boom"}]
    _call(web, "GET", "/api/admin/jobs")
    assert get_jobs.call_args.kwargs == {"status": None, "strict": True}


def test_jobs_with_page_answers_one_page_and_its_total(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    get_job_page = MagicMock(return_value=([JOB_ROW], 123))
    monkeypatch.setattr(data, "get_job_page", get_job_page)
    body = _call(web, "GET", "/api/admin/jobs?page=3&page_size=25&q=50%25_x&sort=duration&dir=asc"
                             "&status=FAILED").json()
    assert get_job_page.call_args.kwargs == {"limit": 25, "offset": 50, "status": "FAILED",
                                             "search": "%50\\%\\_x%", "order": ("duration", False)}
    assert (body["total"], body["page"], body["page_size"]) == (123, 3, 25)
    assert [r["id"] for r in body["rows"]] == [5] and "error_message" not in body["rows"][0]


def test_jobs_page_past_the_end_is_empty_with_the_real_total(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_job_page", MagicMock(return_value=([], 7)))
    assert _call(web, "GET", "/api/admin/jobs?page=9").json() == {"rows": [], "total": 7, "page": 9, "page_size": 50}


@pytest.mark.parametrize("query", ["page=0", "page=1&sort=error_message", "page=1&page_size=7", "page=1&dir=up"])
def test_jobs_bad_grid_value_is_400(web, monkeypatch, query):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_job_page", MagicMock(side_effect=AssertionError("must not be called")))
    assert _call(web, "GET", f"/api/admin/jobs?{query}").status_code == 400


@pytest.mark.parametrize("status", ["done", "", "failed"])
def test_jobs_unknown_status_is_400(web, monkeypatch, status):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_jobs", MagicMock(side_effect=AssertionError("must not be called")))
    assert _call(web, "GET", f"/api/admin/jobs?status={status}").status_code == 400


def test_job_detail_cuts_job_content_to_500_chars(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    detail = {**JOB_ROW, "model": "opus", "prompt": "p" * 501, "output": "short", "result_summary": None,
              "agent_view_id": 3, "attempt": 1}
    monkeypatch.setattr(data, "get_job_detail", lambda conn, job_id: detail if job_id == 5 else None)
    body = _call(web, "GET", "/api/admin/jobs/5").json()
    assert body["prompt"] == "p" * 500 + "..." and body["error_message"] == "x" * 500 + "..."
    assert body["output"] == "short" and body["result_summary"] is None and body["model"] == "opus"
    assert "attempt" not in body
    assert _call(web, "GET", "/api/admin/jobs/6").status_code == 404


def test_agents(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    row = {"id": 3, "code": "dev", "label": "Dev", "workspace_code": "ws", "ingress_count": 2, "build_status": "none"}
    monkeypatch.setattr(data, "get_agents_summary", lambda conn: [row])
    assert _call(web, "GET", "/api/admin/agents").json() == [row]


def test_credentials_send_only_the_allow_list(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    row = {"id": 1, "scope": "claude", "label": "main", "status": "error", "enabled": True,
           "error_msg": "refresh failed: sk-ant-oat01-SECRET", "error_source": "operator", "used_at": T,
           "expires_at": T, "token_limit": 1000, "tokens_used": 250, "call_count": 3, "pct_free": 75.0,
           "token": "t", "access_token": "a", "refresh_token": "r", "credentials": {"x": 1}, "type": "oauth", "priority": 4,
           "limits": {"windows": [{"label": "5h", "used_pct": 20.0, "resets_at": None}], "balance_usd": None},
           "limits_at": T}
    monkeypatch.setattr(data, "get_credentials_with_usage", lambda conn: [row])
    body = _call(web, "GET", "/api/admin/credentials").json()
    assert "SECRET" not in str(body)
    assert body == [{"id": 1, "scope": "claude", "label": "main", "status": "error", "enabled": True,
                     "error_source": "operator", "used_at": "2026-10-02T12:00:00Z",
                     "expires_at": "2026-10-02T12:00:00Z", "token_limit": 1000, "tokens_used": 250,
                     "call_count": 3, "pct_free": 75.0, "type": "oauth", "priority": 4, "limits": row["limits"],
                     "limits_at": "2026-10-02T12:00:00Z"}]


@pytest.mark.parametrize(("action", "fn"), [("clear-error", "do_reset_credential_error"),
                                            ("disable", "do_deregister_credential"),
                                            ("enable", "do_enable_credential")])
def test_credential_writes(web, monkeypatch, action, fn):
    sign_in_as(monkeypatch, ADMIN)
    write = MagicMock(return_value=True)
    monkeypatch.setattr(data, fn, write)
    monkeypatch.setattr(admin_api, "_credential_exists", lambda conn, cid: cid == 4)
    assert _call(web, "POST", f"/api/admin/credentials/4/{action}").status_code == 204
    assert write.call_args.args[1] == 4
    write.reset_mock()
    assert _call(web, "POST", f"/api/admin/credentials/5/{action}").status_code == 404
    write.assert_not_called()


CATALOG = {"id": 4, "source": "module:fake", "labels": ["private-data"], "reviewed": False, "revision": 2}


@pytest.mark.parametrize(("user", "leaves"), [(ADMIN, None), (SUPPORT_USER, ["admin.tools", "admin.tools.classify"])])
def test_tools_list_has_requires_and_catalog_for_admin_only(web, monkeypatch, user, leaves):
    sign_in_as(monkeypatch, user)
    if leaves:
        monkeypatch.setattr(accounts, "held_admin", lambda conn, role: leaves)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    admin = user.role == "admin"
    states = MagicMock(return_value=[("fake", [data.EnablementItem(
        "fake_tool", "tools/fake_tool/is_enabled", True, False, blocked_by="fake_switch", requires="fake_switch",
        review_needed=True, catalog=CATALOG if admin else None)])])
    monkeypatch.setattr(data, "get_tool_states", states)
    body = _call(web, "GET", "/api/admin/tools?scope=agent_view&scope_id=3").json()
    assert states.call_args.args[1:] == ("agent_view", 3)
    assert states.call_args.kwargs == {"with_catalog": admin}
    tool = {"name": "fake_tool", "path": "tools/fake_tool/is_enabled", "enabled": True, "explicit_here": False,
            "blocked_by": "fake_switch", "requires": "fake_switch"}
    assert body == [{"toolset": "fake", "tools": [{**tool, "catalog": CATALOG, "review_needed": True} if admin else tool]}]


FINANSE = {"id": 5, "key": "finanse", "name": "Finanse", "protected": False, "usage": 0}


def test_label_routes_admin_only(web, monkeypatch):
    sign_in_as(monkeypatch, SUPPORT_USER)
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: ["admin.tools", "admin.tools.classify"])
    for name in ("list_labels", "create_label", "rename_label", "delete_label", "classify_tool"):
        monkeypatch.setattr(tool_catalog, name, MagicMock(side_effect=AssertionError("must not be called")))
    for method, path, body in [
        ("GET", "/api/admin/tool-labels", None), ("POST", "/api/admin/tool-labels", {"name": "x"}),
        ("PATCH", "/api/admin/tool-labels/5", {"name": "x"}), ("DELETE", "/api/admin/tool-labels/5", None),
        ("PATCH", "/api/admin/tools/4/classification", {"revision": 0, "labels": []}),
    ]:
        assert _call(web, method, path, body).status_code == 403, (method, path)


def test_label_routes(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(tool_catalog, "list_labels", lambda conn: [FINANSE])
    assert _call(web, "GET", "/api/admin/tool-labels").json() == [FINANSE]
    create = MagicMock(return_value=FINANSE)
    monkeypatch.setattr(tool_catalog, "create_label", create)
    r = _call(web, "POST", "/api/admin/tool-labels", {"name": "Finanse"})
    assert (r.status_code, r.json()) == (201, FINANSE) and create.call_args.args[1:] == ("Finanse",)
    rename = MagicMock(return_value={**FINANSE, "name": "Money"})
    monkeypatch.setattr(tool_catalog, "rename_label", rename)
    assert _call(web, "PATCH", "/api/admin/tool-labels/5", {"name": "Money"}).json()["name"] == "Money"
    assert rename.call_args.args[1:] == (5, "Money")
    delete = MagicMock()
    monkeypatch.setattr(tool_catalog, "delete_label", delete)
    assert _call(web, "DELETE", "/api/admin/tool-labels/5").status_code == 204
    assert delete.call_args.args[1:] == (5,)


def test_classify_route(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    classify = MagicMock(return_value=CATALOG)
    monkeypatch.setattr(tool_catalog, "classify_tool", classify)
    r = _call(web, "PATCH", "/api/admin/tools/4/classification",
              {"revision": 1, "labels": ["private-data"], "new_label": "Finanse", "review": "reviewed"})
    assert (r.status_code, r.json()) == (200, CATALOG)
    assert classify.call_args.args[1:] == (4,)
    assert classify.call_args.kwargs == {"revision": 1, "labels": ["private-data"], "new_label": "Finanse",
                                         "review": "reviewed"}
    _call(web, "PATCH", "/api/admin/tools/4/classification", {"revision": 2, "labels": []})
    assert classify.call_args.kwargs == {"revision": 2, "labels": [], "new_label": None, "review": None}


@pytest.mark.parametrize("body", [
    {}, {"revision": "1", "labels": []}, {"revision": True, "labels": []}, {"revision": 1},
    {"revision": 1, "labels": "private-data"}, {"revision": 1, "labels": [1]},
    {"revision": 1, "labels": [], "new_label": 3}, {"revision": 1, "labels": [], "review": "approved"},
])
def test_classify_route_refuses_a_bad_body(web, monkeypatch, body):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(tool_catalog, "classify_tool", MagicMock(side_effect=AssertionError("must not be called")))
    assert _call(web, "PATCH", "/api/admin/tools/4/classification", body).status_code == 400


@pytest.mark.parametrize("method,path,body,fn,refusal,status", [
    ("POST", "/api/admin/tool-labels", {"name": "x"}, "create_label",
     tool_catalog.CatalogConflict("a label with this name already exists"), 409),
    ("POST", "/api/admin/tool-labels", {"name": ""}, "create_label",
     accounts.AccessError("label name must have 1 to 100 characters"), 400),
    ("PATCH", "/api/admin/tool-labels/1", {"name": "x"}, "rename_label",
     accounts.AccessError("a built-in label cannot be renamed or deleted"), 400),
    ("DELETE", "/api/admin/tool-labels/9", None, "delete_label", accounts.AccessError("label not found"), 404),
    ("PATCH", "/api/admin/tools/4/classification", {"revision": 0, "labels": []}, "classify_tool",
     tool_catalog.CatalogConflict("the tool was changed since it was read; reload it"), 409),
    ("PATCH", "/api/admin/tools/4/classification", {"revision": 0, "labels": ["x"]}, "classify_tool",
     accounts.AccessError("unknown label: x"), 400),
    ("PATCH", "/api/admin/tools/9/classification", {"revision": 0, "labels": []}, "classify_tool",
     accounts.AccessError("tool not found"), 404),
])
def test_label_refusals_name_the_reason(web, monkeypatch, method, path, body, fn, refusal, status):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(tool_catalog, fn, MagicMock(side_effect=refusal))
    r = _call(web, method, path, body)
    assert (r.status_code, r.json()["error"]) == (status, str(refusal))


def test_skills_at_the_default_scope(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    states = MagicMock(return_value=[data.EnablementItem("git-workflow", "skill/git-workflow/is_enabled", False, True)])
    monkeypatch.setattr(data, "get_skill_states", states)
    body = _call(web, "GET", "/api/admin/skills").json()
    assert states.call_args.args[1:] == ("default", 0)
    assert body == [{"name": "git-workflow", "path": "skill/git-workflow/is_enabled", "enabled": False,
                     "explicit_here": True}]


def test_config_modules_lists_names_and_tool_groups(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_module_schemas", lambda: [
        data.ModuleSchema("jira", {"jira_token": {"type": "obscure"}}, {"jira_search": {"limit": {}}})])
    assert _call(web, "GET", "/api/admin/config/modules").json() == [{"name": "jira", "tools": ["jira_search"]}]


def _rf(path, value, secret, **kw):
    return data.ResolvedField(path=path, field_name=path.rsplit("/", 1)[-1], value=value, display_value="****",
                              source="db", field_type="obscure" if secret else "string", label="L", obscure=secret,
                              secret=secret, is_set=True, **kw)


def test_config_fields_never_carry_a_secret_value(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    monkeypatch.setattr(data, "get_module_schemas", lambda: [data.ModuleSchema("jira", {}, {})])
    fields = MagicMock(return_value=[
        _rf("jira/jira_token", "would-be-ciphertext", True),
        _rf("jira/jira_host", "https://example.atlassian.net", False, tester="http", max_length=200,
            options=None, description="Host"),
    ])
    monkeypatch.setattr(data, "get_resolved_fields", fields)
    body = _call(web, "GET", "/api/admin/config?module=jira&scope=workspace&scope_id=2").json()
    assert fields.call_args.args[1:] == ("jira", "workspace", 2)
    assert "would-be-ciphertext" not in str(body)
    assert body[0] == {"path": "jira/jira_token", "label": "L", "description": "", "type": "obscure",
                       "source": "db", "editable": True, "allowed_scopes": ["default", "workspace", "agent_view"],
                       "options": None, "tester": "", "max_length": None, "secret": True, "is_set": True, "operator_only": False}
    assert body[1]["value"] == "https://example.atlassian.net" and body[1]["secret"] is False
    assert (body[1]["tester"], body[1]["max_length"], body[1]["description"]) == ("http", 200, "Host")


def test_config_for_an_unknown_module_is_404(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(data, "get_module_schemas", lambda: [])
    assert _call(web, "GET", "/api/admin/config?module=nope").status_code == 404
    assert _call(web, "GET", "/api/admin/config").status_code == 404


def test_delete_config_refuses_a_secret_path(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(config_write, "validate_web_path",
                        MagicMock(side_effect=config_write.ConfigWriteError("set this field with bin/agento config:set")))
    monkeypatch.setattr(data, "delete_config_override", MagicMock(side_effect=AssertionError("must not be called")))
    r = _call(web, "DELETE", "/api/admin/config", {"path": "jira/jira_token"})
    assert r.status_code == 400 and "config:set" in r.json()["error"]


def test_delete_config(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    check = MagicMock(return_value=False)
    monkeypatch.setattr(config_write, "validate_web_path", check)
    delete = MagicMock(return_value=True)
    monkeypatch.setattr(data, "delete_config_override", delete)
    assert _call(web, "DELETE", "/api/admin/config",
                 {"path": "jira/jira_host", "scope": "agent_view", "scope_id": 3}).status_code == 204
    assert check.call_args.args[1] == "jira/jira_host"
    assert delete.call_args.args[1:] == ("jira/jira_host", "agent_view", 3) and delete.call_args.kwargs == {"actor": ADMIN_ACTOR}
    delete.return_value = False
    assert _call(web, "DELETE", "/api/admin/config", {"path": "jira/jira_host"}).status_code == 404


# --- POST /api/admin/config/test ---------------------------------------------------------

SMTP = "app_monitor/alerts/smtp_host"


@pytest.fixture
def toolbox(monkeypatch):
    """The real runner and toolbox arm; only the capability mint and the toolbox are doubles."""
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    monkeypatch.setattr("agento.framework.config_test.toolbox.rest_capability",
                        lambda **kw: contextlib.nullcontext("tok-rest"))
    monkeypatch.setattr("agento.framework.config_test.toolbox.resolve_toolbox_url", lambda conn: "http://toolbox:3001")
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="127.0.0.1").pass_through()
        yield mock.post("http://toolbox:3001/config-test")


def _test(web, path=SMTP, scope="agent_view", scope_id=3):
    return _call(web, "POST", "/api/admin/config/test", {"path": path, "scope": scope, "scope_id": scope_id})


@pytest.mark.parametrize(("answer", "expected"), [
    ({"status": "ok", "code": "OK", "ms": 12}, {"status": "ok", "code": "OK", "message": "ok (12 ms)"}),
    ({"status": "fail", "code": "AUTH_FAILED", "detail": "535 authentication failed"},
     {"status": "fail", "code": "AUTH_FAILED", "message": "535 authentication failed"}),
    ({"status": "not_configured", "detail": "smtp_host is empty"},
     {"status": "not_configured", "code": "", "message": "smtp_host is empty"}),
])
def test_config_test_relays_a_probe_verdict(web, toolbox, answer, expected):
    toolbox.respond(200, json=answer)
    r = _test(web)
    assert (r.status_code, r.json()) == (200, expected)
    assert toolbox.calls.last.request.url.params["agent_view_id"] == "3"


@pytest.mark.parametrize(("respond", "code"), [
    ({"status_code": 200, "json": {"status": "error", "code": "PROBE_CRASHED",
                                   "detail": "connect http://toolbox:3001 /app/src/agento/toolbox/probes/smtp.js"}},
     "PROBE_CRASHED"),
    ({"status_code": 502}, "TOOLBOX_HTTP_ERROR"),
    ({"status_code": 200, "text": "<html>"}, "TOOLBOX_BAD_BODY"),
])
def test_config_test_error_is_a_fixed_message_never_fail(web, toolbox, respond, code):
    toolbox.respond(**respond)
    body = _test(web).json()
    assert (body["status"], body["code"]) == ("error", code)
    assert body["message"] == admin_api.TEST_ERROR_MESSAGES.get(code, admin_api.TEST_ERROR_GENERIC)
    assert "toolbox:3001" not in body["message"] and "/app/" not in body["message"]


def test_config_test_unreachable_toolbox_names_no_origin(web, toolbox):
    toolbox.side_effect = httpx.ConnectError("boom")
    body = _test(web).json()
    assert body == {"status": "error", "code": "TOOLBOX_UNREACHABLE",
                    "message": admin_api.TEST_ERROR_MESSAGES["TOOLBOX_UNREACHABLE"]}


def _local(monkeypatch, result, reloads):
    monkeypatch.setattr(config_test, "tester_for_field", lambda path: config_test.TesterRef(
        kind=config_test.KIND_LOCAL, label="pair", module="m", module_dir=Path("/m"), class_path="src.t:T"))
    monkeypatch.setattr(admin_api, "_harness_reloader", lambda: lambda: reloads.append(1))
    calls = []
    monkeypatch.setattr(config_test, "run_config_test", lambda conn, path, **kw: calls.append((path, kw)) or result)
    return calls


@pytest.mark.parametrize(("result", "expected"), [
    (config_test.TestResult("ok", "model m is in the account's model list", code="MODEL_OK"),
     {"status": "ok", "code": "MODEL_OK", "message": "model m is in the account's model list"}),
    (config_test.TestResult("fail", "model m is not known", code="MODEL_UNKNOWN"),
     {"status": "fail", "code": "MODEL_UNKNOWN", "message": "model m is not known"}),
    (config_test.TestResult("error", "the tester raised KeyError: /app/secret", code="TESTER_RAISED"),
     {"status": "error", "code": "TESTER_RAISED", "message": admin_api.TEST_ERROR_GENERIC}),
    (config_test.TestResult("error", "could not import /m/src", code="TESTER_UNAVAILABLE"),
     {"status": "error", "code": "TESTER_UNAVAILABLE",
      "message": admin_api.TEST_ERROR_MESSAGES["TESTER_UNAVAILABLE"]}),
])
def test_config_test_runs_a_local_tester_in_web(web, toolbox, monkeypatch, result, expected):
    """C1: web runs a local tester in-process, after the harness registry is current; an
    error gets the same fixed text as a toolbox error (SEC-6)."""
    reloads = []
    calls = _local(monkeypatch, result, reloads)
    r = _test(web, "m/key")
    assert (r.status_code, r.json()) == (200, expected)
    assert calls == [("m/key", {"scope": "agent_view", "scope_id": 3})] and reloads == [1]
    assert not toolbox.called


def test_config_test_local_tester_with_no_harness_registry_is_an_error_never_fail(web, toolbox, monkeypatch):
    calls = _local(monkeypatch, None, [])

    def broken():
        raise RuntimeError("bad manifest /app/code/x")

    monkeypatch.setattr(admin_api, "_harness_reloader", lambda: broken)
    body = _test(web, "m/key").json()
    assert body == {"status": "error", "code": "TESTER_UNAVAILABLE",
                    "message": admin_api.TEST_ERROR_MESSAGES["TESTER_UNAVAILABLE"]}
    assert calls == []


def test_config_test_refuses_a_field_with_no_tester(web, toolbox):
    r = _test(web, "app_monitor/alerts/no_such_field")
    assert r.status_code == 400 and not toolbox.called


@pytest.mark.parametrize(("code", "status"), [("x" * 300, 204), ("x" * 301, 400), ("", 400), ("a b", 400),
                                              ("ż", 400), (7, 400)])
def test_login_code_is_1_to_300_printable_characters(web, monkeypatch, code, status):
    from agento.framework.agent_manager import credential_login

    sign_in_as(monkeypatch, ADMIN)
    put = MagicMock(return_value=None)
    monkeypatch.setattr(credential_login, "put_code", put)
    assert _call(web, "POST", "/api/admin/credential-logins/3/code", {"code": code}).status_code == status
    assert put.called == (status == 204)


@pytest.mark.parametrize(("refused", "status", "code"), [
    ("not_found", 404, "NOT_FOUND"), ("unsupported", 400, "LOGIN_UNSUPPORTED"),
    ("disabled", 409, "CREDENTIAL_DISABLED"), ("not_oauth", 409, "LOGIN_NOT_OAUTH"),
    ("active", 409, "LOGIN_ALREADY_RUNNING")])
def test_login_request_refusals(web, monkeypatch, refused, status, code):
    from agento.framework.agent_manager import credential_login

    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(credential_login, "request_login", lambda *a: refused)
    r = _call(web, "POST", "/api/admin/credentials/4/login")
    assert r.status_code == status and set(r.json()) == {"error", "code"}
    assert r.json()["code"] == code


def test_every_namespace_the_panel_gets_for_a_module_is_its_catalog_namespace(web, monkeypatch, tmp_path):
    from agento.framework import bootstrap, i18n
    from agento.framework.module_loader import parse_module_dir
    from tests.module_writer import write_module

    module_dir = write_module(
        tmp_path / "code", "demo_dir", module_json={"name": "demo"},
        system_json={"mode": {"type": "string", "label": "Mode"}}, config_json={"mode": "a"},
        acl_json={"screens": [{"title": "Demo", "leaves": [{"id": "demo_dir.page", "title": "Open the page"}]}],
                  "operations": [{"id": "demo_dir.act", "title": "Act"}]})
    (tmp_path / "core").mkdir()
    monkeypatch.setattr(bootstrap, "CORE_MODULES_DIR", str(tmp_path / "core"))
    monkeypatch.setattr(bootstrap, "USER_MODULES_DIR", str(tmp_path / "code"))
    monkeypatch.setattr(data, "_module_schema_cache", None)
    monkeypatch.setattr(acl, "_REGISTRY", acl.load((("demo_dir", module_dir),)))
    catalogs = i18n.load(i18n.ordered_sources([parse_module_dir(module_dir)]))
    monkeypatch.setattr(i18n, "_CATALOGS", catalogs)
    english = catalogs.messages["en"]
    sign_in_as(monkeypatch, ADMIN)
    _roles(monkeypatch, SUPPORT)
    monkeypatch.setattr(data, "get_tool_states", MagicMock(return_value=[]))
    conn = MagicMock(name="conn")
    conn.cursor.return_value.__enter__.return_value.fetchone.return_value = {"workspace_id": 4}
    conn.cursor.return_value.__enter__.return_value.fetchall.return_value = []
    from agento.web import server
    monkeypatch.setattr(server, "connect", lambda: conn)

    screens = _call(web, "GET", "/api/admin/roles/support/resources?scope=global").json()["admin"]
    operations = _call(web, "GET", "/api/admin/roles/support/resources?scope=agent_view&scope_id=3").json()["operations"]
    modules = _call(web, "GET", "/api/admin/config/modules").json()

    screen = next(s for s in screens if s["leaves"][0]["id"] == "demo_dir.page")
    operation = next(o for o in operations if o["id"] == "demo_dir.act")
    assert (screen["namespace"], operation["namespace"]) == ("demo", "demo")
    assert "demo" in [m["name"] for m in modules] and "demo_dir" not in [m["name"] for m in modules]
    assert english["demo"] == {
        "module.title": "Demo", "config.mode.label": "Mode", "acl.screen.demo_dir.page": "Demo",
        "acl.demo_dir.page": "Open the page", "acl.demo_dir.act": "Act"}
    assert "demo_dir" not in english


# --- register a credential (AG-90) ---------------------------------------------------------

def _creator(monkeypatch, *leaves):
    sign_in_as(monkeypatch, SUPPORT_USER)
    monkeypatch.setattr(accounts, "held_admin", lambda conn, role: list(leaves) if role == "support" else [])


def _declared(monkeypatch, modes=None):
    modes = {"claude": {"interactive_oauth", "api_key"}} if modes is None else modes
    monkeypatch.setattr(admin_api, "_registration_modes", lambda: modes)


GOOD = {"scope": "claude", "label": "main", "mode": "api_key", "priority": 5, "secret": "sk-ant-api03-SECRET"}


@pytest.mark.parametrize(("change", "code"), [
    ({"label": ""}, "INVALID_REQUEST"), ({"label": "   "}, "INVALID_REQUEST"),
    ({"label": "x" * 101}, "INVALID_REQUEST"), ({"label": "a\nb"}, "INVALID_REQUEST"),
    ({"label": 5}, "INVALID_REQUEST"), ({"scope": 5}, "INVALID_REQUEST"), ({"mode": "x"}, "INVALID_REQUEST"),
    ({"priority": -1}, "CREDENTIAL_PRIORITY_INVALID"), ({"priority": 1001}, "CREDENTIAL_PRIORITY_INVALID"),
    ({"priority": True}, "CREDENTIAL_PRIORITY_INVALID"),
    ({"secret": "a b"}, "INVALID_REQUEST"), ({"secret": ""}, "INVALID_REQUEST"),
    ({"secret": None}, "INVALID_REQUEST"), ({"mode": "interactive_oauth"}, "INVALID_REQUEST"),
])
def test_register_validates_the_body(web, monkeypatch, change, code):
    from agento.framework.agent_manager import credential_login

    _creator(monkeypatch, "admin.credentials.create")
    _declared(monkeypatch)
    request = MagicMock(return_value=1)
    monkeypatch.setattr(credential_login, "request_registration", request)
    r = _call(web, "POST", "/api/admin/credentials", {**GOOD, **change})
    assert r.status_code == 400 and r.json()["code"] == code
    request.assert_not_called()


def test_register_trims_and_sends(web, monkeypatch):
    from agento.framework.agent_manager import credential_login

    _creator(monkeypatch, "admin.credentials.create")
    _declared(monkeypatch)
    request = MagicMock(return_value=12)
    monkeypatch.setattr(credential_login, "request_registration", request)
    r = _call(web, "POST", "/api/admin/credentials", {**GOOD, "label": "  main  ", "secret": " sk-1 "})
    assert (r.status_code, r.json()) == (201, {"login_id": 12})
    kw = request.call_args.kwargs
    assert (kw["label"], kw["secret"], kw["user_id"], kw["priority"]) == ("main", "sk-1", SUPPORT_USER.id, 5)
    request.reset_mock()
    r = _call(web, "POST", "/api/admin/credentials", {**GOOD, "mode": "interactive_oauth", "secret": None})
    assert r.status_code == 201 and request.call_args.kwargs["secret"] is None


@pytest.mark.parametrize(("result", "status", "code"), [
    ("unsupported", 400, "REGISTRATION_UNSUPPORTED"), ("active", 409, "LOGIN_ALREADY_RUNNING"),
    (("label_taken", 9), 409, "CREDENTIAL_LABEL_TAKEN")])
def test_register_maps_refusals(web, monkeypatch, result, status, code):
    from agento.framework.agent_manager import credential_login

    _creator(monkeypatch, "admin.credentials.create")
    _declared(monkeypatch)
    monkeypatch.setattr(credential_login, "request_registration", lambda *a, **k: result)
    r = _call(web, "POST", "/api/admin/credentials", GOOD)
    assert (r.status_code, r.json()["code"]) == (status, code)
    if code == "CREDENTIAL_LABEL_TAKEN":
        assert r.json()["credential_id"] == 9 and r.json()["params"] == {"id": 9}


def test_register_never_echoes_the_secret(web, monkeypatch, caplog):
    from agento.framework.agent_manager import credential_login

    _creator(monkeypatch, "admin.credentials.create")
    _declared(monkeypatch)
    caplog.set_level("DEBUG")
    for result in (3, "unsupported", "active", ("label_taken", 9)):
        monkeypatch.setattr(credential_login, "request_registration", lambda *a, result=result, **k: result)
        r = _call(web, "POST", "/api/admin/credentials", GOOD)
        assert "SECRET" not in r.text
    bad = _call(web, "POST", "/api/admin/credentials", {**GOOD, "secret": "SECRET with space"})
    assert "SECRET" not in bad.text and "SECRET" not in caplog.text


def test_credential_scopes_lists_enabled_modules_only(web, monkeypatch):
    _creator(monkeypatch, "admin.credentials.create")
    from types import SimpleNamespace as NS

    from agento.framework.harness import CredentialRegistrationMode as M

    def provider(scope, *modes):
        return NS(credential_scope=scope, registration_modes=modes)

    declarations = [NS(descriptor=NS(providers=[provider("claude", M.INTERACTIVE_OAUTH, M.API_KEY, M.ACCESS_TOKEN),
                                                provider(None, M.API_KEY)])),
                    NS(descriptor=NS(providers=[provider("pi", M.ACCESS_TOKEN)]))]
    import agento.framework.harness as harness
    monkeypatch.setattr(harness, "enumerate_harness_declarations", lambda root: declarations)
    r = _call(web, "GET", "/api/admin/credential-scopes")
    assert r.status_code == 200 and r.json() == [{"scope": "claude", "modes": ["api_key", "interactive_oauth"]}]


def test_priority_route(web, monkeypatch):
    sign_in_as(monkeypatch, ADMIN)
    store = MagicMock(return_value=True)
    from agento.framework.agent_manager import credential_store
    monkeypatch.setattr(credential_store, "set_credential_priority", store)
    monkeypatch.setattr(admin_api, "_credential_exists", lambda conn, cid: cid == 4)
    assert _call(web, "POST", "/api/admin/credentials/4/priority", {"priority": 7}).status_code == 204
    assert store.call_args.args[1:] == (4, 7)
    assert _call(web, "POST", "/api/admin/credentials/5/priority", {"priority": 7}).status_code == 404
    for bad in (-1, 1001, "7", True, None):
        r = _call(web, "POST", "/api/admin/credentials/4/priority", {"priority": bad})
        assert (r.status_code, r.json()["code"]) == (400, "CREDENTIAL_PRIORITY_INVALID")


def test_priority_route_commits(monkeypatch):
    """`web` never commits after a handler: the write itself must (a lost edit looked like a 204)."""
    from types import SimpleNamespace

    from agento.framework.agent_manager import credential_store
    events = []
    monkeypatch.setattr(credential_store, "set_credential_priority", lambda conn, cid, p: events.append("write") or True)
    monkeypatch.setattr(admin_api, "_credential_exists", lambda conn, cid: True)
    conn = MagicMock()
    conn.commit.side_effect = lambda: events.append("commit")
    req = SimpleNamespace(params={"id": "4"}, json={"priority": 7}, conn=conn)
    assert admin_api.set_credential_priority(req).status == 204
    assert events == ["write", "commit"]


def test_do_set_credential_priority_commits(monkeypatch):
    from agento.framework.agent_manager import credential_store
    store = MagicMock(return_value=True)
    monkeypatch.setattr(credential_store, "set_credential_priority", store)
    conn = MagicMock()
    assert data.do_set_credential_priority(conn, 4, 7) is True
    assert store.call_args.args == (conn, 4, 7)
    conn.ping.assert_called_once()
    conn.commit.assert_called_once()


def test_login_routes_for_a_create_only_user(web, monkeypatch):
    from agento.framework.agent_manager import credential_login

    _creator(monkeypatch, "admin.credentials.create")
    row = {"status": "waiting", "verify_url": None, "user_code": None, "needs_code": 0, "error_code": None,
           "expires_at": None, "credential_id": None, "conflict_label": None, "is_new": 1, "created_by": 3}
    login = {"row": row}
    monkeypatch.setattr(credential_login, "get_login", lambda conn, i: login["row"])
    monkeypatch.setattr(credential_login, "put_code", lambda *a: None)
    monkeypatch.setattr(credential_login, "cancel_login", lambda *a: True)
    r = _call(web, "GET", "/api/admin/credential-logins/8")
    assert r.status_code == 200 and "created_by" not in r.json()
    assert r.json()["is_new"] is True and r.json()["credential_id"] is None and r.json()["conflict_label"] is None
    assert _call(web, "POST", "/api/admin/credential-logins/8/code", {"code": "abc"}).status_code == 204
    assert _call(web, "POST", "/api/admin/credential-logins/8/cancel").status_code == 204
    for changed in ({"is_new": 0}, {"created_by": 99}, {"created_by": None}):
        login["row"] = {**row, **changed}
        for method, path, body in (("GET", "", None), ("POST", "/code", {"code": "abc"}), ("POST", "/cancel", None)):
            assert _call(web, method, f"/api/admin/credential-logins/8{path}", body).status_code == 404
    monkeypatch.setattr(credential_login, "get_login", lambda conn, i: None)
    assert _call(web, "GET", "/api/admin/credential-logins/8").status_code == 404


def test_an_edit_user_reads_any_login(web, monkeypatch):
    from agento.framework.agent_manager import credential_login

    _creator(monkeypatch, "admin.credentials.edit")
    row = {"status": "done", "verify_url": None, "user_code": None, "needs_code": 0, "error_code": None,
           "expires_at": None, "credential_id": 2, "conflict_label": "other", "is_new": 0, "created_by": 99}
    monkeypatch.setattr(credential_login, "get_login", lambda conn, i: row)
    r = _call(web, "GET", "/api/admin/credential-logins/8")
    assert r.status_code == 200 and r.json()["is_new"] is False and r.json()["conflict_label"] == "other"


def test_the_register_leaves_do_not_cross(web, monkeypatch):
    _declared(monkeypatch)
    _creator(monkeypatch, "admin.credentials.create")
    assert _call(web, "POST", "/api/admin/credentials/4/priority", {"priority": 1}).status_code == 403
    assert _call(web, "POST", "/api/admin/credentials/4/login").status_code == 403
    _creator(monkeypatch, "admin.credentials.edit")
    assert _call(web, "POST", "/api/admin/credentials", GOOD).status_code == 403
    assert _call(web, "GET", "/api/admin/credential-scopes").status_code == 403


@pytest.mark.parametrize("path", ["app_monitor/alerts/smtp_tls", "app_monitor/alerts/smtp_host", "core/smtp_host"])
def test_the_panel_neither_sets_nor_deletes_an_operator_only_relay_field(web, monkeypatch, path):
    """SEC-7/SEC-9: turning the TLS opt-out off, or moving the relay, is the operator's, on the real manifests."""
    sign_in_as(monkeypatch, ADMIN)
    monkeypatch.setattr(admin_api, "_scope_exists", lambda conn, scope, scope_id: True)
    monkeypatch.setattr(data, "delete_config_override", MagicMock(side_effect=AssertionError("no delete")))
    monkeypatch.setattr(config_write, "write_config", MagicMock(side_effect=AssertionError("no write")))
    for method, body in (("DELETE", {"path": path}), ("PUT", {"path": path, "value": "0"})):
        r = _call(web, method, "/api/admin/config", body)
        assert r.status_code == 400 and r.json()["code"] == "CONFIG_USE_CLI", (method, path)
