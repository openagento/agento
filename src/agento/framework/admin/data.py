from __future__ import annotations

import contextlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from ..config_resolver import (
    ScopedConfigService,
    _db_path,
    _db_path_tool,
    _env_key,
    _env_key_tool,
    read_config_defaults,
)
from ..config_schema import allowed_scopes as get_allowed_scopes
from ..config_schema import env_allowed, is_operator_only, is_scope_allowed, is_secret_field
from ..config_test.manifest import tester_label
from ..config_validation import max_length_of
from ..harness import HARNESS_OPTION_KEY
from ..scoped_config import Scope


@dataclass
class DashboardData:
    version: str = ""
    python_version: str = ""
    db_connected: bool = False
    module_count: int = 0
    running_jobs: int = 0
    recent_jobs: list[dict] = field(default_factory=list)
    tokens: list[dict] = field(default_factory=list)
    agent_views: list[dict] = field(default_factory=list)


@dataclass
class ModuleSchema:
    name: str
    fields: dict  # field_name -> {type, label, ...}
    tools: dict  # tool_name -> {field_name -> {type, label}}
    module_path: Path | None = None


_ALL_SCOPES: list[str] = [Scope.DEFAULT, Scope.WORKSPACE, Scope.AGENT_VIEW]


@dataclass
class ResolvedField:
    path: str
    field_name: str
    value: str | None
    display_value: str
    source: str  # "env", "db", "db:inherited", "json", "none"
    field_type: str
    label: str
    obscure: bool
    options: list[dict] | None = None  # For select/multiselect: [{"value": ..., "label": ...}]
    editable_at_scope: bool = True
    allowed_scopes: list[str] = field(default_factory=lambda: list(_ALL_SCOPES))
    description: str = ""
    tester: str = ""   # display label of the tester declared on this field, if any
    # Declared `maxLength`, so the editor can run the same shared validation the CLI
    # does. A normalized value rather than the raw system.json dict — ResolvedField is a
    # view model, not a second copy of the schema.
    max_length: int | None = None
    # A secret (config_schema.is_secret_field) has value None and is_set from presence only.
    secret: bool = False
    is_set: bool = False
    # An `operator_only` field: the panel shows it and tests it, but never sets or deletes it.
    operator_only: bool = False


def _count_modules() -> int:
    from ..bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from ..module_discovery import module_dirs_by_name

    return len(module_dirs_by_name(CORE_MODULES_DIR, USER_MODULES_DIR))


def _ensure_conn(conn) -> None:
    """Reconnect if the DB connection has gone stale."""
    conn.ping(reconnect=True)


def get_dashboard_data(conn) -> DashboardData:
    from ..cli._templates import get_package_version

    data = DashboardData(
        version=get_package_version(),
        python_version=sys.version.split()[0],
    )

    # DB connection check
    if conn is not None:
        try:
            conn.ping(reconnect=True)
            data.db_connected = True
        except Exception:
            data.db_connected = False

    # Module count (filesystem-based, no DB needed)
    with contextlib.suppress(Exception):
        data.module_count = _count_modules()

    if conn is None or not data.db_connected:
        return data

    # Running jobs
    with contextlib.suppress(Exception), conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS cnt FROM job WHERE status='RUNNING'")
        row = cur.fetchone()
        data.running_jobs = row["cnt"]

    # Recent jobs
    with contextlib.suppress(Exception), conn.cursor() as cur:
        cur.execute(
            "SELECT j.id, j.type, j.status, j.reference_id, j.created_at, j.finished_at, "
            "av.code AS agent_view_code "
            "FROM job j LEFT JOIN agent_view av ON j.agent_view_id = av.id "
            "ORDER BY j.id DESC LIMIT 3"
        )
        data.recent_jobs = cur.fetchall()

    # Tokens
    with contextlib.suppress(Exception):
        from ..agent_manager.credential_store import list_credentials

        tokens = list_credentials(conn, enabled_only=False, include_credentials=False)
        data.tokens = [
            {
                "id": t.id,
                "scope": t.scope,
                "label": t.label,
                "status": t.status.value,
                "error_msg": t.error_msg,
                "error_source": t.error_source,
                "used_at": t.used_at,
                "expires_at": t.expires_at,
                "enabled": t.enabled,
            }
            for t in tokens
        ]

    # Agent views
    with contextlib.suppress(Exception):
        from ..workspace import get_active_agent_views

        views = get_active_agent_views(conn)
        data.agent_views = [
            {"id": av.id, "code": av.code, "label": av.label, "workspace_id": av.workspace_id}
            for av in views
        ]

    return data


_JOB_FROM = "FROM job j LEFT JOIN agent_view av ON j.agent_view_id = av.id"
# The search reads idx_job_search (sql/059) instead of the wide job rows, when the sort needs no other
# column. MySQL picks a full row scan on its own, so the index is named.
_JOB_SEARCH_FROM = "FROM job j FORCE INDEX (idx_job_search) LEFT JOIN agent_view av ON j.agent_view_id = av.id"
_SEARCH_INDEX_SORTS = {"id", "type", "status", "view", "ref"}
# Today's panel search, moved into SQL: the space-joined fields, a NULL as an empty part. The explicit
# collation makes it case- and accent-insensitive whatever the server default is.
_JOB_SEARCH = (
    "CONCAT_WS(' ', j.id, j.type, j.status, COALESCE(av.code, ''), COALESCE(j.reference_id, '')) "
    "COLLATE utf8mb4_0900_ai_ci LIKE %s ESCAPE '\\\\'"
)
JOB_ORDERS = {
    "id": "j.id", "type": "j.type", "status": "CAST(j.status AS CHAR)", "view": "av.code",
    "ref": "j.reference_id", "created": "j.created_at", "started": "j.started_at",
    "finished": "j.finished_at", "duration": "TIMESTAMPDIFF(SECOND, j.started_at, j.finished_at)",
    "input_tokens": "j.input_tokens", "output_tokens": "j.output_tokens", "source": "j.source",
    "agent_type": "j.agent_type", "error_class": "j.error_class",
}


def _job_where(*, status=None, source=None, agent_view_code=None, search=None) -> tuple[str, list]:
    conditions: list[str] = []
    params: list = []
    if status:
        conditions.append("j.status = %s")
        params.append(status)
    if source:
        conditions.append("j.source = %s")
        params.append(source)
    if agent_view_code:
        conditions.append("av.code = %s")
        params.append(agent_view_code)
    if search:
        conditions.append(_JOB_SEARCH)
        params.append(search)
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), params


def get_jobs(
    conn,
    *,
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
    source: str | None = None,
    agent_view_code: str | None = None,
    strict: bool = False,
) -> list[dict]:
    return _job_rows(conn, limit=limit, offset=offset, status=status, source=source,
                     agent_view_code=agent_view_code, strict=strict)


def _job_rows(conn, *, limit, offset, status=None, source=None, agent_view_code=None, strict=False,
              search=None, order=("id", True), with_total=False) -> list[dict]:
    if conn is None:
        return []

    def _query() -> list[dict]:
        _ensure_conn(conn)
        where, params = _job_where(status=status, source=source, agent_view_code=agent_view_code, search=search)
        key, desc = order
        direction = "DESC" if desc else "ASC"
        # NULL order is MySQL's: first ascending, last descending.
        # A deferred join: the sort reads (key, id) pairs and the full rows are fetched for one page only.
        # 500k jobs: a sort by agent view 0.7 s → 0.15 s.
        sql = (
            "SELECT j.id, j.type, j.status, j.source, j.reference_id, j.agent_type, "
            "j.created_at, j.started_at, j.finished_at, j.input_tokens, j.output_tokens, "
            "j.error_class, j.error_message, "
            "av.code AS agent_view_code"
            + (", page.total " if with_total else " ")
            + f"FROM (SELECT j.id, {JOB_ORDERS[key]} AS sort_key"
            + (", COUNT(*) OVER () AS total" if with_total else "")
            + f" {_JOB_SEARCH_FROM if search and key in _SEARCH_INDEX_SORTS else _JOB_FROM}{where} ORDER BY "
            + (f"j.id {direction}" if key == "id" else f"sort_key {direction}, j.id {direction}")
            + " LIMIT %s OFFSET %s) page "
            "JOIN job j ON j.id = page.id LEFT JOIN agent_view av ON j.agent_view_id = av.id "
            f"ORDER BY page.sort_key {direction}, j.id {direction}"
        )
        with conn.cursor() as cur:
            cur.execute(sql, [*params, limit, offset])
            return list(cur.fetchall())

    # strict=True lets query errors propagate — callers like `job:list` (an observability command) must
    # NOT have a DB failure silently rendered as "no jobs". The admin TUI keeps the default swallow.
    if strict:
        return _query()
    try:
        return _query()
    except Exception:
        return []


def get_job_page(conn, *, limit: int, offset: int, status: str | None = None, search: str | None = None,
                 order: tuple[str, bool] = ("id", True)) -> tuple[list[dict], int]:
    """One page of jobs and the count of all that match. ``search`` is a LIKE pattern
    (``web.grid.contains``); ``order`` is (a JOB_ORDERS key, descending). Errors propagate."""
    rows = _job_rows(conn, limit=limit, offset=offset, status=status, search=search, order=order, strict=True,
                     with_total=search is not None)
    if rows and search is not None:
        return rows, rows[0]["total"]
    if len(rows) < limit and (rows or offset == 0):
        return rows, offset + len(rows)
    return rows, count_jobs(conn, status=status, search=search)


def count_jobs(conn, *, status: str | None = None, search: str | None = None) -> int:
    """The total that a page of jobs is part of, from the same WHERE. Errors propagate."""
    _ensure_conn(conn)
    where, params = _job_where(status=status, search=search)
    source = _JOB_SEARCH_FROM if search else "FROM job j"
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS n {source}{where}", params)
        return int(cur.fetchone()["n"])


def get_job_detail(conn, job_id: int) -> dict | None:
    if conn is None:
        return None
    try:
        _ensure_conn(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT j.*, av.code AS agent_view_code "
                "FROM job j LEFT JOIN agent_view av ON j.agent_view_id = av.id "
                "WHERE j.id = %s",
                (job_id,),
            )
            return cur.fetchone()
    except Exception:
        return None


def get_credentials_with_usage(conn, *, window_hours: int = 24) -> list[dict]:
    if conn is None:
        return []
    try:
        _ensure_conn(conn)
        from ..agent_manager.credential_store import list_credentials
        from ..agent_manager.models import UsageSummary
        from ..agent_manager.usage_store import get_usage_by_credential

        tokens = list_credentials(conn, enabled_only=False, include_credentials=False)
        by_id = get_usage_by_credential(conn, [t.id for t in tokens], window_hours)
        results = []
        for t in tokens:
            usage = by_id.get(t.id) or UsageSummary(credential_id=t.id, total_tokens=0, call_count=0)
            pct_free = 100.0
            if t.token_limit > 0:
                pct_free = max(0.0, (1 - usage.total_tokens / t.token_limit) * 100)
            results.append({
                "id": t.id,
                "scope": t.scope,
                "label": t.label,
                "status": t.status.value,
                "error_msg": t.error_msg,
                "error_source": t.error_source,
                "used_at": t.used_at,
                "expires_at": t.expires_at,
                "token_limit": t.token_limit,
                "enabled": t.enabled,
                "tokens_used": usage.total_tokens,
                "call_count": usage.call_count,
                "pct_free": round(pct_free, 1),
                "type": t.type,
                "priority": t.priority,
                "limits": t.limits,
                "limits_at": t.limits_at,
            })
        return results
    except Exception:
        return []


def get_agents_summary(conn) -> list[dict]:
    if conn is None:
        return []
    try:
        _ensure_conn(conn)
        from ..workspace import get_active_agent_views

        views = get_active_agent_views(conn)

        # Ingress counts
        ingress_counts: dict[int, int] = {}
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(
                "SELECT agent_view_id, COUNT(*) AS cnt "
                "FROM ingress_identity WHERE is_active = 1 "
                "GROUP BY agent_view_id"
            )
            for row in cur.fetchall():
                ingress_counts[row["agent_view_id"]] = row["cnt"]

        # Build status
        build_status: dict[int, str] = {}
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(
                "SELECT wb.agent_view_id, wb.status "
                "FROM workspace_build wb "
                "INNER JOIN ("
                "  SELECT agent_view_id, MAX(created_at) AS max_created "
                "  FROM workspace_build GROUP BY agent_view_id"
                ") latest ON wb.agent_view_id = latest.agent_view_id "
                "AND wb.created_at = latest.max_created"
            )
            for row in cur.fetchall():
                build_status[row["agent_view_id"]] = row["status"]

        # Workspace labels
        ws_labels: dict[int, str] = {}
        ws_ids = {av.workspace_id for av in views}
        if ws_ids:
            with contextlib.suppress(Exception), conn.cursor() as cur:
                placeholders = ",".join(["%s"] * len(ws_ids))
                cur.execute(
                    f"SELECT id, code FROM workspace WHERE id IN ({placeholders})",
                    tuple(ws_ids),
                )
                for row in cur.fetchall():
                    ws_labels[row["id"]] = row["code"]

        results = []
        for av in views:
            results.append({
                "id": av.id,
                "code": av.code,
                "label": av.label,
                "workspace_code": ws_labels.get(av.workspace_id, ""),
                "ingress_count": ingress_counts.get(av.id, 0),
                "build_status": build_status.get(av.id, "none"),
            })
        return results
    except Exception:
        return []


_module_schema_cache: list[ModuleSchema] | None = None


def get_module_schemas() -> list[ModuleSchema]:
    global _module_schema_cache
    if _module_schema_cache is not None:
        return _module_schema_cache

    from ..bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from ..module_discovery import scan_all_modules
    from ..module_status import filter_enabled

    schemas: list[ModuleSchema] = []
    for m in filter_enabled(scan_all_modules(CORE_MODULES_DIR, USER_MODULES_DIR)):
        if not m.config and not m.tools:
            continue
        tool_fields: dict = {}
        for tool in m.tools:
            tool_name = tool.get("name", "")
            fields = tool.get("fields", {})
            if fields:
                tool_fields[tool_name] = fields
        schemas.append(ModuleSchema(
            name=m.name,
            fields=dict(m.config),
            tools=tool_fields,
            module_path=m.path,
        ))

    _module_schema_cache = schemas
    return schemas


def clear_module_schema_cache() -> None:
    global _module_schema_cache
    _module_schema_cache = None


def get_resolved_fields(conn, module: str, scope: str = Scope.DEFAULT, scope_id: int = 0) -> list[ResolvedField]:
    schemas = get_module_schemas()
    target = None
    for s in schemas:
        if s.name == module:
            target = s
            break
    if target is None:
        return []

    if conn is not None:
        _ensure_conn(conn)

    config_defaults = read_config_defaults(target.module_path) if target.module_path else {}

    # Single resolver owns the ENV -> scoped DB -> config.json fallback-order
    # decision (incl. db:inherited). Value extraction below stays raw — no type
    # coercion. A secret is never resolved at all (see _secret_source).
    svc = ScopedConfigService(conn, scope, scope_id)

    def _display_source(rv_source: str, inherited: bool) -> str:
        if rv_source == "config.json":
            return "json"
        if rv_source == "db" and inherited:
            return "db:inherited"
        return rv_source

    def _field(path: str, field_name: str, field_schema: dict, value, source: str, *, secret: bool,
               tester: str) -> ResolvedField:
        field_type = field_schema.get("type", "string")
        is_set = source != "none"
        display_value = "****" if secret and is_set else (value if value is not None else "")
        editable = is_scope_allowed(field_schema, scope)
        if not editable:
            display_value = f"{display_value} [readonly]" if display_value else "[readonly]"
        return ResolvedField(
            path=path,
            field_name=field_name,
            value=value,
            display_value=display_value,
            source=source,
            field_type=field_type,
            label=field_schema.get("label", field_name),
            obscure=field_type == "obscure",
            options=_field_options(field_schema, svc) if field_type in ("select", "multiselect") else None,
            editable_at_scope=editable,
            allowed_scopes=get_allowed_scopes(field_schema),
            description=field_schema.get("description", ""),
            tester=tester,
            max_length=max_length_of(field_schema),
            secret=secret,
            is_set=is_set,
            operator_only=is_operator_only(field_schema),
        )

    results: list[ResolvedField] = []

    def _collect(owner: str, owner_schema: ModuleSchema, defaults: dict, *, borrowed: bool = False) -> None:
        for field_name, field_schema in owner_schema.fields.items():
            if borrowed and _hidden_harness_option(field_schema, owner, svc):
                continue
            if not borrowed and _hidden_provider_option(field_schema, svc):
                continue
            db_path = _db_path(owner, field_name)
            env_key = _env_key(owner, field_name)
            secret = is_secret_field(field_schema)
            if secret:
                value = None
                source = _secret_source(svc, db_path, env_key if env_allowed(field_schema) else None,
                                        defaults.get(field_name) is not None)
            else:
                rv, inherited = svc.resolve_field_with_source(owner, field_name, field_schema, defaults)
                source = _display_source(rv.source, inherited)
                if source == "env":
                    value = os.environ.get(env_key)
                elif source in ("db", "db:inherited"):
                    value = svc.overrides.get(db_path, (None, False))[0]
                elif source == "json":
                    value = _json_text(defaults[field_name])
                else:
                    value = None
            results.append(_field(
                f"{owner}/{field_name}", field_name, field_schema, value, source, secret=secret,
                tester=tester_label(owner, owner_schema.module_path, field_schema),
            ))

    _collect(module, target, config_defaults)
    if module == AGENT_VIEW_MODULE:
        # A harness's native-config passthrough is set per agent_view, so it belongs
        # beside the harness selector rather than on a module node the operator would
        # otherwise have to know about. The field marks itself (`harness_option`); the
        # ones for other harnesses are hidden — see `harness_options.py`.
        for other in schemas:
            if other.name == module or not any(
                fs.get(HARNESS_OPTION_KEY) for fs in other.fields.values()
            ):
                continue
            other_defaults = read_config_defaults(other.module_path) if other.module_path else {}
            _collect(other.name, other, other_defaults, borrowed=True)

    # Tool fields
    tool_defaults = config_defaults.get("tools", {})
    for tool_name, tool_fields in target.tools.items():
        tool_json = tool_defaults.get(tool_name, {})
        for field_name, field_schema in tool_fields.items():
            db_path = _db_path_tool(module, tool_name, field_name)
            env_key = _env_key_tool(module, tool_name, field_name)
            secret = is_secret_field(field_schema)
            if secret:
                value = None
                # A tool field has no allowEnv: the resolver always reads its ENV key.
                source = _secret_source(svc, db_path, env_key, tool_json.get(field_name) is not None)
            else:
                rv, inherited = svc.resolve_tool_field_with_source(
                    module, tool_name, field_name, field_schema, config_defaults
                )
                source = _display_source(rv.source, inherited)
                if source == "env":
                    value = os.environ.get(env_key)
                elif source in ("db", "db:inherited"):
                    value = svc.overrides.get(db_path, (None, False))[0]
                elif source == "json":
                    value = _json_text(tool_json[field_name])
                else:
                    value = None
            results.append(_field(
                f"{module}/tools/{tool_name}/{field_name}", field_name, field_schema, value, source,
                secret=secret, tester="",   # tool fields are gated by is_enabled, never tested
            ))

    return results


def _json_text(value) -> str:
    """A config.json default as the text a DB value would hold: ``true``, not Python's ``True``."""
    return value if isinstance(value, str) else json.dumps(value)


def _secret_source(svc, db_path: str, env_key: str | None, has_default: bool) -> str:
    """Where a secret resolves from, by presence alone, in the resolver's order (ENV, DB,
    config.json). Its value is never read, so nothing is decrypted (SEC-2). ``env_key`` is
    None when the field refuses the ENV source."""
    if env_key is not None and os.environ.get(env_key) is not None:
        return "env"
    if svc.overrides.get(db_path, (None, False))[0] is not None:
        return "db" if svc.is_set_at_scope(db_path) else "db:inherited"
    return "json" if has_default else "none"


def get_workspaces(conn) -> list[dict]:
    if conn is None:
        return []
    try:
        _ensure_conn(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT id, code, label, is_active FROM workspace ORDER BY id")
            return cur.fetchall()
    except Exception:
        return []


def get_agent_views(conn, workspace_id: int | None = None) -> list[dict]:
    if conn is None:
        return []
    try:
        _ensure_conn(conn)
        sql = "SELECT id, code, label, workspace_id, is_active FROM agent_view"
        params: list = []
        if workspace_id is not None:
            sql += " WHERE workspace_id = %s"
            params.append(workspace_id)
        sql += " ORDER BY id"
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    except Exception:
        return []


def set_config_value(
    conn, path: str, value: str, scope: str = Scope.DEFAULT, scope_id: int = 0,
) -> list[tuple[str, str]]:
    """Save a config value, repairing any dependent the new value invalidates.

    Shares ``config_write.write_config`` with ``config:set`` — saving a harness here without the repair
    would leave the very broken (harness, provider) pair the CLI prevents. Returns the
    dependents that were rewritten so the TUI can tell the operator.
    """
    from ..config_write import write_config

    _ensure_conn(conn)
    _encrypted, changed = write_config(conn, path, value, scope=scope, scope_id=scope_id)
    return changed


def delete_config_override(conn, path: str, scope: str = Scope.DEFAULT, scope_id: int = 0, *,
                           actor=None) -> bool:
    """Delete one override. With an ``actor`` (the panel) the actor is re-checked under its row lock
    first, like the write (SEC-7); a refusal raises ``AccessError``."""
    from ..core_config import config_delete

    _ensure_conn(conn)
    if actor is None:
        result = config_delete(conn, path, scope=scope, scope_id=scope_id)
        conn.commit()
        return result
    from ..access.accounts import _in_transaction, _lock_actor_and

    def work(cur):
        _lock_actor_and(cur, actor, leaf="admin.config.edit")
        return config_delete(conn, path, scope=scope, scope_id=scope_id)

    return _in_transaction(conn, work)


# --- Tool/skill enablement (Access screen) ------------------------------------
#
# Opt-in model: a tool/skill is enabled only when its resolved is_enabled value
# is '1'. These helpers feed the Access screen's checkbox lists; the checkbox
# state is the *resolved* value at the selected scope (so inherited '1's show as
# checked), and `explicit_here` tells whether a row is set at this very scope.


@dataclass
class EnablementItem:
    name: str
    path: str  # core_config_data path, e.g. tools/<name>/is_enabled
    enabled: bool  # the tool's OWN resolved value at the selected scope == '1'
    explicit_here: bool  # a row exists at this exact (scope, scope_id)
    # Nearest ancestor in the manifest `requires` chain that is not enabled, else None. The
    # tool is therefore unavailable at runtime even when `enabled` is True. Optional so
    # get_skill_states (skills have no masters) is unaffected.
    blocked_by: str | None = None
    requires: str | None = None  # the manifest master, so the panel can evaluate an unsaved draft
    review_needed: bool = False  # the live contract of a connector tool is not approved (not "blocked" for another reason)
    catalog: dict | None = None  # admin only: {id, source, labels, reviewed, revision}


def get_all_skill_names(conn) -> list[str]:
    """All synced skills, alphabetical. Empty if the skill module/table is absent."""
    if conn is None:
        return []
    try:
        _ensure_conn(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM skill_registry ORDER BY name")
            return [row["name"] for row in cur.fetchall()]
    except Exception:
        return []


def _scan_tools_by_toolset(conn=None) -> list[tuple[str, list[tuple[str, str]]]]:
    """All registered tools as ``(name, catalog source)``, grouped by toolset, toolsets and names sorted.

    A tool's group is its ``toolset`` field in module.json (declared next to the
    tool), falling back to the module name when absent. Tools from different
    modules that share a ``toolset`` are grouped together. Enumerates manifests
    directly (like ``tool:list``) so field-less tools are included. With ``conn``, the
    ``module_tool`` rows of opted-in modules are listed too.
    """
    from ..bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from ..declared_tools import declared_tools
    from ..module_discovery import scan_all_modules
    from ..module_status import filter_enabled
    from ..tool_catalog import SOURCE_PREFIX

    groups: dict[str, list[tuple[str, str]]] = {}
    enabled = filter_enabled(scan_all_modules(CORE_MODULES_DIR, USER_MODULES_DIR))
    for m in enabled if conn is None else declared_tools(conn, enabled):
        for tool in m.tools:
            name = tool.get("name")
            if not name:
                continue
            toolset = tool.get("toolset") or m.name
            groups.setdefault(toolset, []).append((name, f"{SOURCE_PREFIX}{m.name}"))
    return [(toolset, sorted(names)) for toolset, names in sorted(groups.items())]


def get_tool_states(conn, scope: str = Scope.DEFAULT, scope_id: int = 0, *,
                    with_catalog: bool = False) -> list[tuple[str, list[EnablementItem]]]:
    """Resolved tool enablement grouped by toolset, for the Tools screen.

    Resolution routes through the single config service (ScopedConfigService).
    Tool names are snake_case, so ``.get()`` is dash-safe and honors a config.json
    first-class default and ENV (module-agnostic ``tools/<name>/is_enabled``
    defaults included, via the literal-path fallback in ``ScopedConfigService``).

    ``enabled`` is the tool's OWN resolved value — that is what a checkbox toggle
    writes. ``blocked_by`` carries effectiveness: a tool whose declared ``requires``
    master is off is denied at runtime even when its own value is ``1``.
    ``with_catalog`` adds each tool's catalog row (effective labels, review status), joined by
    source and name: a reserved native tool and a connector master can share a name.
    """
    if conn is None:
        return []

    from ..config_resolver import ScopedConfigService
    from ..tool_enablement import blocked_by, scan_tool_requires, tool_resolver

    _ensure_conn(conn)
    svc = ScopedConfigService(conn, scope, scope_id)
    requires = scan_tool_requires(conn)
    _resolve = tool_resolver(conn, svc, requires)

    catalog = {}
    if with_catalog:
        from ..tool_catalog import load_catalog

        catalog = {(t.source, t.tool_name): {"id": t.id, "source": t.source, "labels": sorted(t.labels),
                                             "reviewed": t.reviewed, "revision": t.revision}
                   for t in load_catalog(conn, manifests=())}

    from ..declared_tools import unreviewed_tools

    unreviewed = unreviewed_tools(conn) if with_catalog else set()  # review state is for the admin role only

    def _item(name: str, source: str) -> EnablementItem:
        path = f"tools/{name}/is_enabled"
        return EnablementItem(
            name, path, _resolve(name), svc.is_set_at_scope(path),
            blocked_by=blocked_by(name, requires, _resolve), requires=requires.get(name),
            review_needed=(source, name) in unreviewed, catalog=catalog.get((source, name)),
        )

    return [(toolset, [_item(*n) for n in names]) for toolset, names in _scan_tools_by_toolset(conn)]


def get_skill_states(conn, scope: str = Scope.DEFAULT, scope_id: int = 0) -> list[EnablementItem]:
    """Resolved skill enablement (alphabetical) for the Skills screen.

    Skill names may contain dashes (e.g. ``git-workflow``), which the service's
    ``.get()`` path-normalizes; read the merged ``.overrides`` to stay dash-exact.
    """
    if conn is None:
        return []

    from ..config_resolver import ScopedConfigService

    _ensure_conn(conn)
    svc = ScopedConfigService(conn, scope, scope_id)

    def _item(name: str) -> EnablementItem:
        path = f"skill/{name}/is_enabled"
        entry = svc.overrides.get(path)
        return EnablementItem(name, path, entry is not None and entry[0] == "1", svc.is_set_at_scope(path))

    return [_item(s) for s in get_all_skill_names(conn)]


def do_reset_credential_error(conn, credential_id: int) -> bool:
    from ..agent_manager.credential_store import clear_credential_error

    _ensure_conn(conn)
    result = clear_credential_error(conn, credential_id)
    conn.commit()
    return result


def do_set_credential_priority(conn, credential_id: int, priority: int) -> bool:
    from ..agent_manager.credential_store import set_credential_priority

    _ensure_conn(conn)
    result = set_credential_priority(conn, credential_id, priority)
    conn.commit()
    return result


def do_deregister_credential(conn, credential_id: int) -> bool:
    from ..agent_manager.credential_store import deregister_credential

    _ensure_conn(conn)
    result = deregister_credential(conn, credential_id)
    conn.commit()
    return result


def do_enable_credential(conn, credential_id: int) -> bool:
    from ..agent_manager.credential_store import enable_credential

    _ensure_conn(conn)
    result = enable_credential(conn, credential_id)
    conn.commit()
    return result


def _dependency_value(svc, path: str) -> str | None:
    """The effective value of one non-secret path this screen depends on: a per-path read,
    never ``resolve_all()``, which decrypts every secret in the scope (SEC-2). A read that
    fails leaves the dependent unnarrowed (or shown), never broken."""
    try:
        return svc.get(path)
    except Exception:
        return None


AGENT_VIEW_MODULE = "agent_view"


def _hidden_harness_option(field_schema: dict, owner: str, svc) -> bool:
    """Skip a harness-owned field the view's harness does not own.

    Same effective-value source as ``_hidden_provider_option``; an unset or unresolvable
    harness leaves every passthrough visible — see ``is_harness_option_hidden``.
    """
    from ..harness import is_harness_option_hidden

    if not field_schema.get(HARNESS_OPTION_KEY):
        return True
    return is_harness_option_hidden(
        field_schema, module=owner, harness=_dependency_value(svc, "agent_view/harness"),
    )


def _hidden_provider_option(field_schema: dict, svc) -> bool:
    """Skip a provider-option field the selected provider does not declare.

    The harness and provider are the effective values (ENV, a broader scope, config.json),
    which raw DB rows at this scope do not show. Resolution failures leave the field
    visible — see ``is_provider_option_hidden``.
    """
    from ..harness import PROVIDER_OPTION_KEY, is_provider_option_hidden

    if not field_schema.get(PROVIDER_OPTION_KEY):
        return False
    return is_provider_option_hidden(
        field_schema,
        harness=_dependency_value(svc, "agent_view/harness"),
        provider=_dependency_value(svc, "agent_view/provider"),
    )


def _field_options(field_schema: dict, svc) -> list[dict] | None:
    """Select options for the TUI: literal, or resolved from ``options_source``.

    A dependent select (provider depends on harness) is narrowed by the **effective**
    value of the field it depends on: a view inheriting its harness from the default
    scope, or one set purely via ``CONFIG__AGENT_VIEW__HARNESS``, would otherwise appear
    to have no harness and get the unnarrowed union of every harness's providers.
    """
    from ..config_schema_options import field_options

    depends_on = field_schema.get("depends_on")
    depends_value = _dependency_value(svc, depends_on) if depends_on else None
    return field_options(field_schema, depends_on_value=depends_value) or None
