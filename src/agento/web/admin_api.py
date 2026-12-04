"""Admin panel API: what the admin TUI shows, and the admin writes of the panel.

Each route names its admin panel leaf (``acl``); server.py checks it before the handler. Every response is built from an explicit
allow-list of fields: a row from ``framework.admin.data`` is never sent as it is.
"""
from __future__ import annotations

import functools
import logging
import re
from datetime import datetime

from agento.framework import i18n, tool_catalog
from agento.framework.access import accounts, acl
from agento.framework.admin import data

from . import api, grid
from .api import Request, Response, Route, _access_error, _actor, _body, _iso, _positive_int, _r, error

_SCOPES = ("default", "workspace", "agent_view")
_SCOPE_TABLES = {"workspace": "workspace", "agent_view": "agent_view"}
_ID = re.compile(r"[0-9]{1,10}")


def _ts(value) -> str | None:
    return _iso(value) if isinstance(value, datetime) else None


def _scope_exists(conn, scope: str, scope_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(f"SELECT 1 FROM {_SCOPE_TABLES[scope]} WHERE id = %s", (scope_id,))
        return cur.fetchone() is not None


def config_scope(req: Request, src: dict) -> tuple[str, int] | Response:
    """``(scope, scope_id)`` from a JSON body or a query string; an unknown id is 404 (SEC-7)."""
    scope, scope_id = src.get("scope", "default"), src.get("scope_id", 0)
    if scope not in _SCOPES:
        return error(400, f"scope must be one of {', '.join(_SCOPES)}", code="INVALID_REQUEST")
    if scope == "default":
        return scope, 0
    if isinstance(scope_id, str) and _ID.fullmatch(scope_id):
        scope_id = int(scope_id)  # a query string carries text
    if not _positive_int(scope_id):
        return error(400, "scope_id must be a positive integer", code="INVALID_REQUEST")
    if not _scope_exists(req.conn, scope, scope_id):
        return error(404, "not found", code="NOT_FOUND")
    return scope, scope_id


def scopes(req: Request) -> Response:
    return Response(200, {
        "workspaces": [{"id": w["id"], "code": w["code"], "label": w["label"], "is_active": bool(w["is_active"])}
                       for w in data.get_workspaces(req.conn)],
        "agent_views": [{"id": v["id"], "code": v["code"], "label": v["label"], "workspace_id": v["workspace_id"],
                         "is_active": bool(v["is_active"])} for v in data.get_agent_views(req.conn)],
    })


def _credential_head(t: dict) -> dict:
    # error_msg is CLI stderr and can quote a prompt or a credential (SEC-6): it is never sent.
    return {"id": t["id"], "scope": t["scope"], "label": t["label"], "status": t["status"],
            "enabled": bool(t["enabled"]),
            "error_source": t.get("error_source"), "used_at": _ts(t.get("used_at")),
            "expires_at": _ts(t.get("expires_at"))}


def dashboard(req: Request) -> Response:
    d = data.get_dashboard_data(req.conn)
    return Response(200, {
        "version": d.version, "python_version": d.python_version, "db_connected": d.db_connected,
        "module_count": d.module_count, "running_jobs": d.running_jobs,
        "recent_jobs": [{"id": j["id"], "type": j["type"], "status": j["status"], "reference_id": j["reference_id"],
                         "agent_view_code": j["agent_view_code"], "created_at": _ts(j["created_at"]),
                         "finished_at": _ts(j["finished_at"])} for j in d.recent_jobs],
        "credentials": [_credential_head(t) for t in d.tokens],
        "agent_views": [{"id": v["id"], "code": v["code"], "label": v["label"], "workspace_id": v["workspace_id"]}
                        for v in d.agent_views],
    })


JOB_STATUSES = ("TODO", "RUNNING", "SUCCESS", "FAILED", "DEAD")
_JOB_FIELDS = ("id", "type", "status", "source", "reference_id", "agent_type", "agent_view_code",
               "input_tokens", "output_tokens", "error_class")
_JOB_TIMES = ("created_at", "started_at", "finished_at")
# Job content, cut as the TUI cuts it: the work product an admin inspects (plan: Security notes).
_JOB_CONTENT = ("prompt", "output", "result_summary", "error_message")
_CONTENT_MAX = 500


def _job(row: dict) -> dict:
    return {**{k: row.get(k) for k in _JOB_FIELDS}, **{k: _ts(row.get(k)) for k in _JOB_TIMES}}


def _cut(value):
    if not isinstance(value, str) or len(value) <= _CONTENT_MAX:
        return value
    return value[:_CONTENT_MAX] + "..."


def jobs(req: Request) -> Response:
    status = req.query.get("status")
    if status is not None and status not in JOB_STATUSES:
        return error(400, f"status must be one of {', '.join(JOB_STATUSES)}", code="INVALID_REQUEST")
    if "page" not in req.query:
        return Response(200, [_job(j) for j in data.get_jobs(req.conn, status=status, strict=True)])
    g = grid.parse_grid(req.query, sorts=data.JOB_ORDERS, default_sort="id")
    if isinstance(g, Response):
        return g
    search = grid.contains(g.q) if g.q else None
    rows, total = data.get_job_page(req.conn, limit=g.page_size, offset=g.offset, status=status, search=search,
                                    order=(g.sort, g.desc))
    return Response(200, grid.page_body([_job(j) for j in rows], total, g))


def job_detail(req: Request) -> Response:
    row = data.get_job_detail(req.conn, int(req.params["id"]))
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    return Response(200, {**_job(row), "model": row.get("model"),
                          **{k: _cut(row.get(k)) for k in _JOB_CONTENT}})


def agents(req: Request) -> Response:
    keys = ("id", "code", "label", "workspace_code", "ingress_count", "build_status")
    return Response(200, [{k: a[k] for k in keys} for a in data.get_agents_summary(req.conn)])


def credentials(req: Request) -> Response:
    usage = ("token_limit", "tokens_used", "call_count", "pct_free")
    # `limits` is what credential:limits read from the provider: windows and a balance, no secret.
    return Response(200, [{**_credential_head(t), **{k: t[k] for k in usage}, "type": t.get("type"),
                           "priority": t["priority"], "limits": t.get("limits"), "limits_at": _ts(t.get("limits_at"))}
                          for t in data.get_credentials_with_usage(req.conn)])


def _credential_exists(conn, credential_id: int) -> bool:
    # Not get_credential(): that reads and decrypts the payload.
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM credential WHERE id = %s", (credential_id,))
        return cur.fetchone() is not None


def _credential_write(req: Request, write) -> Response:
    credential_id = int(req.params["id"])
    if not _credential_exists(req.conn, credential_id):
        return error(404, "not found", code="NOT_FOUND")
    write(req.conn, credential_id)
    return Response(204)


def clear_credential_error(req: Request) -> Response:
    return _credential_write(req, data.do_reset_credential_error)


def disable_credential(req: Request) -> Response:
    return _credential_write(req, data.do_deregister_credential)


def enable_credential(req: Request) -> Response:
    return _credential_write(req, data.do_enable_credential)


def _registration_modes() -> dict[str, set[str]]:
    # From the di.json declarations, without importing a harness module (web loads none) (PLC).
    from agento.framework.harness import enumerate_harness_declarations
    from agento.framework.module_discovery import resolve_module_root

    modes: dict[str, set[str]] = {}
    for d in enumerate_harness_declarations(resolve_module_root()):
        for p in d.descriptor.providers:
            if p.credential_scope:
                modes.setdefault(p.credential_scope, set()).update(str(m) for m in p.registration_modes)
    return modes


# The panel offers these two modes only; a token mode has no panel form.
_PANEL_MODES = ("interactive_oauth", "api_key")


def credential_scopes(req: Request) -> Response:
    return Response(200, [{"scope": scope, "modes": sorted(m for m in modes if m in _PANEL_MODES)}
                          for scope, modes in sorted(_registration_modes().items())
                          if any(m in _PANEL_MODES for m in modes)])


_LOGIN_REFUSED = {
    "not_found": (404, "not found", "NOT_FOUND"),
    "unsupported": (400, "this credential cannot sign in from the panel", "LOGIN_UNSUPPORTED"),
    "disabled": (409, "the credential is disabled", "CREDENTIAL_DISABLED"),
    "not_oauth": (409, "only a subscription (OAuth) credential can sign in again", "LOGIN_NOT_OAUTH"),
    "active": (409, "a sign-in for this credential is already running", "LOGIN_ALREADY_RUNNING"),
}
# Printable ASCII with no space; encrypted, it fits credential_login.code_box.
_LOGIN_CODE = re.compile(r"[!-~]{1,300}")
# 1 to 100 characters, no control character (the label shows in the panel and in logs).
_LABEL_TEXT = re.compile(r"[^\x00-\x1f\x7f-\x9f]{1,100}")


def start_credential_login(req: Request) -> Response:
    from agento.framework.agent_manager import credential_login

    oauth = {scope for scope, modes in _registration_modes().items() if "interactive_oauth" in modes}
    result = credential_login.request_login(req.conn, int(req.params["id"]), req.session.user.id, oauth)
    if isinstance(result, str):
        status, message, code = _LOGIN_REFUSED[result]
        return error(status, message, code=code)
    return Response(201, {"id": result})


def _priority_invalid() -> Response:
    return error(400, "priority must be an integer from 0 to 1000", code="CREDENTIAL_PRIORITY_INVALID")


def _text(body: dict, key: str) -> str | None:
    value = body.get(key)
    return value.strip() if isinstance(value, str) else None


def register_credential(req: Request) -> Response:
    """Start a sign-in that makes a NEW credential. The secret goes to the login row, encrypted,
    and is never in an answer or a log (SEC-6)."""
    from agento.framework.agent_manager import credential_login
    from agento.framework.agent_manager.credential_store import validate_priority

    body = _body(req)
    scope, label, mode, secret = _text(body, "scope"), _text(body, "label"), body.get("mode"), body.get("secret")
    if not scope or not label or not _LABEL_TEXT.fullmatch(label) or mode not in _PANEL_MODES:
        return error(400, "scope, label and mode are not valid", code="INVALID_REQUEST")
    if mode == "api_key":
        secret = _text(body, "secret")
        if not secret or not _LOGIN_CODE.fullmatch(secret):
            return error(400, "the secret must be 1 to 300 printable characters with no space", code="INVALID_REQUEST")
    elif secret is not None:
        return error(400, "this mode takes no secret", code="INVALID_REQUEST")
    try:
        priority = validate_priority(body.get("priority"))
    except ValueError:
        return _priority_invalid()
    result = credential_login.request_registration(
        req.conn, scope=scope, label=label, mode=mode, priority=priority, secret=secret,
        user_id=req.session.user.id, modes=_registration_modes())
    if isinstance(result, tuple):
        holder = result[1]
        return error(409, "this name is taken", code="CREDENTIAL_LABEL_TAKEN", params={"id": holder},
                     extra={"credential_id": holder})
    if result == "unsupported":
        return error(400, "this scope and mode cannot be registered from the panel", code="REGISTRATION_UNSUPPORTED")
    if result == "active":
        return error(409, "a sign-in for this credential is already running", code="LOGIN_ALREADY_RUNNING")
    return Response(201, {"login_id": result})


def set_credential_priority(req: Request) -> Response:
    from agento.framework.agent_manager import credential_store

    try:
        priority = credential_store.validate_priority(_body(req).get("priority"))
    except ValueError:
        return _priority_invalid()
    return _credential_write(req, lambda conn, cid: data.do_set_credential_priority(conn, cid, priority))


def _login_row(req: Request) -> dict | None:
    """The login row the user may reach, else ``None`` (404). A user with `edit` reaches any
    login. One with `create` only reaches the new-credential login that user started: the row
    is the check, so another's id looks like no row (SEC-7)."""
    from agento.framework.agent_manager import credential_login

    row = credential_login.get_login(req.conn, int(req.params["id"]))
    if row is None or accounts.may(req.conn, req.session.user, _CRED_EDIT):
        return row
    return row if bool(row["is_new"]) and row["created_by"] == req.session.user.id else None


def credential_login_state(req: Request) -> Response:
    row = _login_row(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    return Response(200, {"status": row["status"], "verify_url": row["verify_url"], "user_code": row["user_code"],
                          "needs_code": bool(row["needs_code"]), "error_code": row["error_code"],
                          "expires_at": _ts(row["expires_at"]), "credential_id": row["credential_id"],
                          "conflict_label": row["conflict_label"], "is_new": bool(row["is_new"])})


def credential_login_code(req: Request) -> Response:
    from agento.framework.agent_manager import credential_login

    code = _body(req).get("code")
    if not isinstance(code, str) or not _LOGIN_CODE.fullmatch(code):
        return error(400, "the code must be 1 to 300 printable characters with no space", code="LOGIN_CODE_INVALID")
    refused = "not_found" if _login_row(req) is None else credential_login.put_code(req.conn, int(req.params["id"]), code)
    if refused == "not_found":
        return error(404, "not found", code="NOT_FOUND")
    if refused:
        return error(409, "this sign-in does not wait for a code", code="LOGIN_NOT_WAITING_FOR_CODE")
    return Response(204)


def cancel_credential_login(req: Request) -> Response:
    from agento.framework.agent_manager import credential_login

    if _login_row(req) is None or not credential_login.cancel_login(req.conn, int(req.params["id"])):
        return error(404, "not found", code="NOT_FOUND")
    return Response(204)


_TOOL_KEYS = ("name", "path", "enabled", "explicit_here", "blocked_by", "requires")


def _is_admin(req: Request) -> bool:
    """Tool labels and review status are for the admin role only (PRD §4), whatever leaves a role holds."""
    return req.session.user.role == "admin"


def tools(req: Request) -> Response:
    scope = config_scope(req, req.query)
    if isinstance(scope, Response):
        return scope
    admin = _is_admin(req)
    extra = ("catalog", "review_needed") if admin else ()
    return Response(200, [{"toolset": toolset, "tools": [{k: getattr(t, k) for k in _TOOL_KEYS + extra} for t in items]}
                          for toolset, items in data.get_tool_states(req.conn, *scope, with_catalog=admin)])


def _catalog_error(exc: accounts.AccessError) -> Response:
    if isinstance(exc, tool_catalog.CatalogConflict):
        return error(409, str(exc), code=exc.code, params=exc.params)
    return _access_error(exc)


def _admin_only(handler):
    @functools.wraps(handler)
    def guarded(req: Request) -> Response:
        if not _is_admin(req):
            return error(403, "forbidden", code="FORBIDDEN")
        try:
            return handler(req)
        except accounts.AccessError as exc:
            return _catalog_error(exc)
    return guarded


@_admin_only
def tool_labels(req: Request) -> Response:
    return Response(200, tool_catalog.list_labels(req.conn))


@_admin_only
def create_tool_label(req: Request) -> Response:
    return Response(201, tool_catalog.create_label(req.conn, _body(req).get("name")))


@_admin_only
def rename_tool_label(req: Request) -> Response:
    return Response(200, tool_catalog.rename_label(req.conn, int(req.params["id"]), _body(req).get("name")))


@_admin_only
def delete_tool_label(req: Request) -> Response:
    tool_catalog.delete_label(req.conn, int(req.params["id"]))
    return Response(204)


@_admin_only
def classify_tool(req: Request) -> Response:
    body = _body(req)
    revision, labels = body.get("revision"), body.get("labels")
    new_label, review = body.get("new_label"), body.get("review")
    if not isinstance(revision, int) or isinstance(revision, bool):
        return error(400, "revision must be an integer", code="INVALID_REQUEST")
    if not isinstance(labels, list) or not all(isinstance(k, str) for k in labels):
        return error(400, "labels must be a list of label keys", code="INVALID_REQUEST")
    if new_label is not None and not isinstance(new_label, str):
        return error(400, "new_label must be a string or null", code="INVALID_REQUEST")
    if review not in ("reviewed", "to_review", None):
        return error(400, "review must be reviewed, to_review or null", code="INVALID_REQUEST")
    return Response(200, tool_catalog.classify_tool(req.conn, int(req.params["id"]), revision=revision,
                                                    labels=labels, new_label=new_label, review=review))


def skills(req: Request) -> Response:
    scope = config_scope(req, req.query)
    if isinstance(scope, Response):
        return scope
    keys = ("name", "path", "enabled", "explicit_here")  # a skill has no `requires` master
    return Response(200, [{k: getattr(s, k) for k in keys} for s in data.get_skill_states(req.conn, *scope)])


def config_modules(req: Request) -> Response:
    return Response(200, [{"name": m.name, "tools": sorted(m.tools)} for m in data.get_module_schemas()])


def _config_field(f: data.ResolvedField) -> dict:
    out = {"path": f.path, "label": f.label, "description": f.description, "type": f.field_type,
           "source": f.source, "editable": f.editable_at_scope, "allowed_scopes": f.allowed_scopes,
           "options": f.options, "tester": f.tester, "max_length": f.max_length, "secret": f.secret,
           "is_set": f.is_set, "operator_only": f.operator_only}
    if not f.secret:
        out["value"] = f.value
    return out


def get_config(req: Request) -> Response:
    scope = config_scope(req, req.query)
    if isinstance(scope, Response):
        return scope
    module = req.query.get("module")
    if module not in {m.name for m in data.get_module_schemas()}:
        return error(404, "not found", code="NOT_FOUND")
    return Response(200, [_config_field(f) for f in data.get_resolved_fields(req.conn, module, *scope)])


def delete_config(req: Request) -> Response:
    from agento.framework import config_write

    body = _body(req)
    scope = config_scope(req, body)
    if isinstance(scope, Response):
        return scope
    path = body.get("path")
    try:
        config_write.validate_web_path(req.conn, path)  # the check PUT makes: never a secret path
    except config_write.ConfigWriteError as exc:
        return error(400, str(exc), code=exc.code, params=exc.params)
    try:
        deleted = data.delete_config_override(req.conn, path, *scope, actor=_actor(req))
    except accounts.AccessError as exc:
        return error(403, "forbidden", code=exc.code)
    if not deleted:
        return error(404, "not found", code="NOT_FOUND")
    return Response(204)


# An ERROR's own text can name the toolbox origin or a path inside it (SEC-6), so the browser
# gets a message chosen by code. ok / fail / not_configured text is the probe's, redacted
# where the values live (config_test/runner.py).
TEST_ERROR_MESSAGES = {
    "NO_TESTER": "This field declares no tester.",
    "TESTER_UNAVAILABLE": "The tester of this field cannot load.",
    "BAD_RESULT": "The tester gave a result that is not valid.",
    "SCOPE_ID_INVALID": "The scope id is not valid for this test.",
    "SCOPE_UNSUPPORTED": "This test cannot run at this scope. The toolbox tests the default and agent view scopes only.",
    "TOOLBOX_URL_INVALID": "The core/toolbox/url value is not a usable URL.",
    "TOOLBOX_UNREACHABLE": "The toolbox is not reachable.",
    "CAPABILITY_UNAVAILABLE": "The test cannot get a toolbox capability.",
    "TOOLBOX_HTTP_ERROR": "The toolbox refused the test.",
    "TOOLBOX_BAD_BODY": "The toolbox answer cannot be read.",
}
TEST_ERROR_GENERIC = "The test could not check this value. Run bin/agento config:test for the details."
log = logging.getLogger(__name__)


@functools.cache
def _harness_reloader():
    """web runs no bootstrap(); a local tester (the model check) needs the harness registry."""
    from agento.framework.harness.loader import harness_reloader

    return harness_reloader()


def run_tester(req: Request) -> Response:
    from agento.framework import config_test

    body = _body(req)
    scope = config_scope(req, body)
    if isinstance(scope, Response):
        return scope
    path = body.get("path")
    ref = config_test.tester_for_field(path) if isinstance(path, str) else None
    if ref is None:
        return error(400, "this field declares no tester", code="CONFIG_NO_TESTER")
    if ref.kind == config_test.KIND_LOCAL:
        # In-process, as config:test does in cron (D-BACKEND-2). The registry follows
        # modules.json, so module:enable needs no web restart.
        try:
            _harness_reloader()()
        except Exception as exc:
            log.warning("config test: the harness registry cannot load (%s)", type(exc).__name__)
            return Response(200, {"status": config_test.ERROR, "code": "TESTER_UNAVAILABLE",
                                  "message": TEST_ERROR_MESSAGES["TESTER_UNAVAILABLE"]})
    result = config_test.run_config_test(req.conn, path, scope=scope[0], scope_id=scope[1])
    message = (TEST_ERROR_MESSAGES.get(result.code, TEST_ERROR_GENERIC) if result.status == config_test.ERROR
               else result.message)
    return Response(200, {"status": result.status, "code": result.code, "message": message})


def set_config(req: Request) -> Response:
    from agento.framework.config_write import ConfigWriteError, save_config

    body = _body(req)
    scope = config_scope(req, body)
    if isinstance(scope, Response):
        return scope
    try:
        # No secret value from the browser (D-PANEL-ADMIN-1): allow_secret=False writes only a provably plain field.
        _encrypted, reset = save_config(
            req.conn, body.get("path"), body.get("value"), scope=scope[0], scope_id=scope[1],
            allow_secret=False, actor=_actor(req),
        )
    except ConfigWriteError as exc:
        if str(exc) == "not allowed":
            return error(403, "forbidden", code="FORBIDDEN")
        return error(400, str(exc), code=exc.code, params=exc.params)
    # No admin route returns a secret value; a repaired dependent is named, not shown.
    return Response(200, {"path": body.get("path"), "reset": [p for p, _v in reset]})


def _role(conn, code: str) -> dict | None:
    return next((r for r in accounts.list_roles(conn) if r["code"] == code), None)


def roles(req: Request) -> Response:
    return Response(200, accounts.list_roles(req.conn))


def role_detail(req: Request) -> Response:
    code = req.params["code"]
    if not (role := _role(req.conn, code)):
        return error(404, "not found", code="NOT_FOUND")
    return Response(200, {**role, "scopes": accounts.role_scopes(req.conn, code)})


def create_role(req: Request) -> Response:
    body = _body(req)
    try:
        role = accounts.create_role(req.conn, body.get("code"), body.get("label"), actor=_actor(req))
    except accounts.AccessError as exc:
        return _access_error(exc)
    return Response(201, role)


def update_role(req: Request) -> Response:
    code, body = req.params["code"], _body(req)
    if "label" not in body:
        return error(400, "nothing to change", code="INVALID_REQUEST")
    try:
        accounts.rename_role(req.conn, code, body["label"], actor=_actor(req))
    except accounts.AccessError as exc:
        return _access_error(exc)
    return Response(200, _role(req.conn, code))


def delete_role(req: Request) -> Response:
    try:
        accounts.delete_role(req.conn, req.params["code"], actor=_actor(req))
    except accounts.AccessError as exc:
        return _access_error(exc)
    return Response(204)


def _role_scope(req: Request, src: dict) -> tuple[str, int] | Response:
    """A known role and one grant scope: ``global`` (the admin panel), a workspace or a view."""
    if not _role(req.conn, req.params["code"]):
        return error(404, "not found", code="NOT_FOUND")
    if src.get("scope") == "global":
        return "global", 0
    scope = config_scope(req, src)
    if not isinstance(scope, Response) and scope[0] == "default":
        return error(400, "scope must be one of global, workspace, agent_view", code="INVALID_REQUEST")
    return scope


def _namespace(registry: acl.Acl, resource: str) -> str:
    """The catalog namespace of a resource title: that of its module, or ``panel`` for the
    framework file. The registry names a module by its directory; the catalog knows its namespace."""
    owner = registry.owner(resource)
    return i18n.current().namespaces.get(owner, owner) if owner else i18n.PANEL_NAMESPACE


def role_resources(req: Request) -> Response:
    """The role page tree: each resource ``granted`` at exactly this scope, ``inherited`` from the
    view's workspace (a workspace grant reaches every view in it), or ``builtin`` (admin). The
    global scope is the admin panel leaves only."""
    scope = _role_scope(req, req.query)
    if isinstance(scope, Response):
        return scope
    code, (kind, scope_id) = req.params["code"], scope
    registry = acl.registry()
    if kind == "global":
        held = set(accounts.held_admin(req.conn, code))
        return Response(200, {"admin": [
            {"screen": screen, "namespace": _namespace(registry, leaves[0][0]),
             "leaves": [{"id": leaf, "title": title, "granted": leaf in held,
                         "builtin": code == "admin"} for leaf, title in leaves]}
            for screen, leaves in registry.screens]})
    view_id, workspace_id = (scope_id, None) if kind == "agent_view" else (None, scope_id)
    with req.conn.cursor() as cur:
        if view_id is not None:
            cur.execute("SELECT workspace_id FROM agent_view WHERE id = %s", (view_id,))
            workspace_id = cur.fetchone()["workspace_id"]
        cur.execute(
            f"SELECT grant_kind, name, agent_view_id FROM role_grant WHERE role = %s AND {accounts._SCOPE_MATCH}",
            (code, view_id, workspace_id),
        )
        rows = cur.fetchall()
    granted = {(r["grant_kind"], r["name"]) for r in rows if (r["agent_view_id"] is None) == (view_id is None)}
    inherited = {(r["grant_kind"], r["name"]) for r in rows if view_id is not None and r["agent_view_id"] is None}

    def flags(kind_: str, name: str) -> dict:
        return {"granted": (kind_, name) in granted, "inherited": (kind_, name) in inherited}

    return Response(200, {
        "operations": [{"id": op, "title": title, "namespace": _namespace(registry, op), **flags("operation", op),
                        "builtin": accounts.is_builtin_resource(code, op)}
                       for op, title in sorted(accounts.grantable_operations().items())],
        # `enabled` is effective here: a tool whose `requires` master is off is off.
        "toolsets": [{"toolset": toolset, "tools": [{"name": t.name, "enabled": t.enabled and not t.blocked_by,
                                                     **flags("tool", t.name)} for t in items]}
                     for toolset, items in data.get_tool_states(req.conn, kind, scope_id)],
    })


def set_role_resources(req: Request) -> Response:
    body = _body(req)
    scope = _role_scope(req, body)
    if isinstance(scope, Response):
        return scope
    kind, scope_id = scope
    names = {"tools": [], "operations": body.get("admin")} if kind == "global" else \
        {f"{kind}_id": scope_id, "tools": body.get("tools"), "operations": body.get("operations")}
    try:
        result = accounts.set_role_grants(req.conn, req.params["code"], **names, actor=_actor(req))
    except accounts.AccessError as exc:
        return _access_error(exc)
    return Response(200, result)


_ROLE = r"/api/admin/roles/(?P<code>[a-z][a-z0-9_]{1,15})"
_CRED = r"/api/admin/credentials/(?P<id>[0-9]{1,10})"
_LOGIN = r"/api/admin/credential-logins/(?P<id>[0-9]{1,19})"
_CRED_EDIT = "admin.credentials.edit"
_CRED_CREATE = "admin.credentials.create"
_LOGIN_ACL = (_CRED_EDIT, _CRED_CREATE)
_TOOL = r"/api/admin/tools/(?P<id>[0-9]{1,10})"
_LABEL = r"/api/admin/tool-labels/(?P<id>[0-9]{1,10})"
_CLASSIFY = "admin.tools.classify"

ROUTES: list[Route] = [
    # Any core leaf: the core ScopePicker is its one reader.
    _r("GET", "/api/admin/scopes", scopes, acl=tuple(sorted(acl.core().resources))),
    _r("GET", "/api/admin/dashboard", dashboard, acl="admin.dashboard"),
    _r("GET", "/api/admin/jobs", jobs, acl="admin.jobs"),
    _r("GET", r"/api/admin/jobs/(?P<id>[0-9]{1,19})", job_detail, acl="admin.jobs"),
    _r("GET", "/api/admin/agents", agents, acl="admin.agents"),
    _r("GET", "/api/admin/credentials", credentials, acl="admin.credentials"),
    _r("GET", "/api/admin/credential-scopes", credential_scopes, acl=_CRED_CREATE),
    _r("POST", "/api/admin/credentials", register_credential, json_body=True, acl=_CRED_CREATE),
    _r("POST", _CRED + "/priority", set_credential_priority, json_body=True, acl=_CRED_EDIT),
    _r("POST", _CRED + "/clear-error", clear_credential_error, acl=_CRED_EDIT),
    _r("POST", _CRED + "/disable", disable_credential, acl=_CRED_EDIT),
    _r("POST", _CRED + "/enable", enable_credential, acl=_CRED_EDIT),
    _r("POST", _CRED + "/login", start_credential_login, acl=_CRED_EDIT),
    _r("GET", _LOGIN, credential_login_state, acl=_LOGIN_ACL),
    _r("POST", _LOGIN + "/code", credential_login_code, json_body=True, acl=_LOGIN_ACL),
    _r("POST", _LOGIN + "/cancel", cancel_credential_login, acl=_LOGIN_ACL),
    _r("GET", "/api/admin/tools", tools, acl="admin.tools"),
    _r("PATCH", _TOOL + "/classification", classify_tool, json_body=True, acl=_CLASSIFY),
    _r("GET", "/api/admin/tool-labels", tool_labels, acl="admin.tools"),
    _r("POST", "/api/admin/tool-labels", create_tool_label, json_body=True, acl=_CLASSIFY),
    _r("PATCH", _LABEL, rename_tool_label, json_body=True, acl=_CLASSIFY),
    _r("DELETE", _LABEL, delete_tool_label, acl=_CLASSIFY),
    _r("GET", "/api/admin/skills", skills, acl="admin.skills"),
    _r("GET", "/api/admin/config/modules", config_modules, acl="admin.config"),
    _r("GET", "/api/admin/config", get_config, acl="admin.config"),
    _r("PUT", "/api/admin/config", set_config, json_body=True, acl="admin.config.edit"),
    _r("DELETE", "/api/admin/config", delete_config, json_body=True, acl="admin.config.edit"),
    _r("POST", "/api/admin/config/test", run_tester, json_body=True, acl="admin.config.edit"),
    # The Users tab shows and picks a role by its label from this list, so every Users leaf reads it.
    _r("GET", "/api/admin/roles", roles, acl=("admin.roles", "admin.users", "admin.users.create", "admin.users.edit", "admin.users.invite")),
    _r("POST", "/api/admin/roles", create_role, json_body=True, acl="admin.roles.create"),
    _r("GET", _ROLE, role_detail, acl="admin.roles"),
    _r("PATCH", _ROLE, update_role, json_body=True, acl="admin.roles.edit"),
    _r("DELETE", _ROLE, delete_role, acl="admin.roles.delete"),
    _r("GET", _ROLE + "/resources", role_resources, acl="admin.roles"),
    _r("PUT", _ROLE + "/resources", set_role_resources, json_body=True, acl="admin.roles.edit"),
]
api.ROUTES.extend(ROUTES)
