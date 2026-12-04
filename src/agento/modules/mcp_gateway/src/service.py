"""Connector administration (plan §7). One service for the panel routes, the CLI and the cron sync.

A secret header is encrypted here with ``framework.crypto.encrypt`` and is never decrypted by Python: only
the toolbox reads it (SEC-1). The row keeps the secret header NAMES beside the ciphertext, so the panel can
list them. Every discovery goes through the toolbox ``/admin/mcp_gateway/{test,sync}`` endpoints; the
caller of ``apply_sync_result`` is the one that dispatches ``connector_status_change_after`` (EVT-2).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from agento.framework.config_test.toolbox import resolve_toolbox_url
from agento.framework.crypto import encrypt
from agento.framework.declared_tools import APPROVED_SQL, key_identity
from agento.framework.event_manager import get_event_manager
from agento.framework.events import ConnectorStatusChangeAfter
from agento.framework.toolbox_capability import rest_capability

logger = logging.getLogger(__name__)

MODULE = "mcp_gateway"
SOURCE = f"module:{MODULE}"
MAX_CONNECTORS = 20
IDENTIFIER = re.compile(r"(?!.*__)[a-z][a-z0-9_]{1,15}")
HEADER_NAME = re.compile(r"[a-z0-9-]{1,64}")
# Printable ASCII only, as the toolbox's TRANSMITTABLE: the stored value is the sent value (SEC-1).
_TRANSMITTABLE = re.compile(r"[\x20-\x7e]*")
_RESERVED = frozenset({"mcp-session-id", "mcp-protocol-version", "host", "content-length", "cookie",
                       "transfer-encoding", "connection"})
AUTH_TYPES = ("none", "bearer", "headers")
MAX_HEADERS = 20
MAX_URL = 2048
# The status of a connector after a sync or test; `connector_status_change_after` carries it.
STATUSES = ("pending", "connecting", "connected", "degraded", "error")


class ConnectorError(Exception):
    """A refusal with an HTTP status and a code the panel translates."""

    def __init__(self, status: int, message: str, *, code: str, params: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.params = status, code, params


def _bad(code: str, message: str, status: int = 400, **params) -> ConnectorError:
    return ConnectorError(status, message, code=code, params=params or None)


# ---- validation ----------------------------------------------------------------------------------------------


def check_identifier(value: object) -> str:
    if not (isinstance(value, str) and IDENTIFIER.fullmatch(value)):
        raise _bad("CONNECTOR_BAD_IDENTIFIER", "the identifier is 2 to 16 lowercase letters, digits or _, no double _")
    return value


def native_identities() -> set[str]:
    """The switch identities of every tool a module.json declares, of EVERY discovered module: the loaded ones
    and the disabled ones too (TBX-2). A connector never owns one of them: its master switch would be the key of
    that tool (SEC-7), also after the module is enabled again. Read per call, so a tool declared later counts."""
    from agento.framework.bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR, get_manifests
    from agento.framework.module_discovery import scan_all_modules

    manifests = [*get_manifests(), *scan_all_modules(CORE_MODULES_DIR, USER_MODULES_DIR)]
    return {key_identity(t["name"]) for m in manifests for t in m.tools
            if isinstance(t, dict) and isinstance(t.get("name"), str)}


def _refuse_native(identifier: str, native: set[str]) -> None:
    if key_identity(identifier) in native:
        raise _bad("CONNECTOR_NAME_CONFLICT", "a native tool has this name", 409, name=identifier)


def check_body(body: object) -> dict:
    if not isinstance(body, dict):
        raise _bad("CONNECTOR_BAD_BODY", "the body must be a JSON object")
    return body


def check_name(value: object) -> str:
    if not (isinstance(value, str) and 1 <= len(value.strip()) <= 100):
        raise _bad("CONNECTOR_BAD_NAME", "the name must be 1 to 100 characters")
    return value.strip()


def check_url(value: object) -> str:
    """An http(s) URL with a host and no user info (``connector_url_credentials``)."""
    if not isinstance(value, str) or len(value) > MAX_URL:
        raise _bad("CONNECTOR_BAD_URL", "the URL is required and at most 2048 characters")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise _bad("CONNECTOR_BAD_URL", "the URL is not valid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise _bad("CONNECTOR_BAD_URL", "the URL must be http or https with a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise _bad("CONNECTOR_URL_CREDENTIALS", "the URL must not hold a user name or a password")
    if parts.fragment:
        raise _bad("CONNECTOR_BAD_URL", "the URL must not have a fragment")
    return value


def origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, lowercase host and port. A change of it clears the secrets (S11)."""
    parts = urlsplit(url)
    default = {"http": 80, "https": 443}[parts.scheme]
    return parts.scheme, (parts.hostname or "").lower(), parts.port or default


def _header(entry: object, auth_type: str) -> tuple[str, str]:
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not isinstance(entry.get("value"), str):
        raise _bad("CONNECTOR_BAD_HEADER", "a header needs a name and a value")
    if not isinstance(entry.get("secret", False), bool):
        raise _bad("CONNECTOR_BAD_HEADER", "the secret flag of a header is true or false")
    name = entry["name"].lower()
    value = entry["value"].strip(" ")
    if not HEADER_NAME.fullmatch(name) or not _TRANSMITTABLE.fullmatch(value):
        raise _bad("CONNECTOR_BAD_HEADER", "a header name is a-z, 0-9 and -; a value is printable ASCII")
    if name in _RESERVED or name.startswith("proxy-") or (name == "authorization" and auth_type != "bearer"):
        raise _bad("CONNECTOR_RESERVED_HEADER", "this header name is reserved", name=name)
    return name, value


def build_headers(auth_type: object, headers: object, bearer_token: object) -> tuple[dict, dict]:
    """``(public, secret)`` header dicts of a create or a secret write. Names are lowercase and unique over both."""
    if auth_type not in AUTH_TYPES:
        raise _bad("CONNECTOR_BAD_AUTH", "the auth type is none, bearer or headers")
    entries = headers if headers is not None else []
    if not isinstance(entries, list) or len(entries) > MAX_HEADERS:
        raise _bad("CONNECTOR_BAD_HEADER", f"headers is a list of at most {MAX_HEADERS}")
    public: dict[str, str] = {}
    secret: dict[str, str] = {}
    for entry in entries:
        name, value = _header(entry, auth_type)
        if name in public or name in secret:
            raise _bad("CONNECTOR_DUPLICATE_HEADER", "a header name appears twice", name=name)
        if isinstance(entry, dict) and entry.get("secret") is True:
            if value == "":
                raise _bad("CONNECTOR_BAD_HEADER", "a secret header is never empty")
            secret[name] = value
        else:
            public[name] = value
    if auth_type == "bearer":
        token = bearer_token.strip() if isinstance(bearer_token, str) else ""
        if not token or not _TRANSMITTABLE.fullmatch(token) or " " in token:
            raise _bad("CONNECTOR_BAD_TOKEN", "a bearer connector needs a token without spaces")
        if "authorization" in public or "authorization" in secret:
            raise _bad("CONNECTOR_DUPLICATE_HEADER", "a header name appears twice", name="authorization")
        secret["authorization"] = f"Bearer {token}"
        if len(secret) != 1:
            raise _bad("CONNECTOR_BAD_AUTH", "a bearer connector has no other secret header")
    elif bearer_token not in (None, ""):
        raise _bad("CONNECTOR_BAD_TOKEN", "a token is only for the bearer auth type")
    if auth_type == "none" and secret:
        raise _bad("CONNECTOR_BAD_AUTH", "auth type none has no secret header")
    if auth_type == "headers" and not secret:
        raise _bad("CONNECTOR_BAD_AUTH", "auth type headers needs at least one secret header")
    return public, secret


def _seal(secret: dict) -> tuple[str | None, str]:
    """The ciphertext of the secret headers and the JSON list of their names (never a value)."""
    if not secret:
        return None, "[]"
    return encrypt(json.dumps(secret)), json.dumps(sorted(secret))


# ---- reading ---------------------------------------------------------------------------------------------------

_LIST_SQL = (
    "SELECT mc.id, mc.identifier, mc.name, mc.url, mc.auth_type, mc.status, mc.server_info, mc.protocol_version,"
    " mc.last_connected_at, mc.last_synced_at, mc.last_error, mc.config_revision, mc.synced_revision,"
    " mc.public_headers, mc.secret_header_names, mc.secret_headers IS NOT NULL AS has_secret,"
    " (SELECT COUNT(*) FROM mcp_connector_tool t JOIN module_tool m ON m.id = t.module_tool_id"
    "  WHERE t.connector_id = mc.id AND m.present = 1) AS tool_count,"
    " (SELECT COUNT(*) FROM mcp_connector_tool t JOIN module_tool mt ON mt.id = t.module_tool_id"
    "  LEFT JOIN tool_catalog c ON c.source = CONCAT('module:', mt.module) AND c.tool_name = mt.tool_name"
    "  WHERE t.connector_id = mc.id AND mt.present = 1"
    "  AND NOT COALESCE(" + APPROVED_SQL + ", 0)) AS review_count,"
    " (SELECT d.value FROM core_config_data d WHERE d.scope = 'default' AND d.scope_id = 0"
    "  AND d.path = CONCAT('tools/', mc.identifier, '/is_enabled')) AS enabled_value"
    " FROM mcp_connector mc"
)


def connector_id_of(conn, identifier: str) -> int:
    """The id of the connector with this identifier (the Tools screen knows a connector only by its toolset name)."""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM mcp_connector WHERE identifier = %s", (identifier,))
        row = cur.fetchone()
    if not row:
        raise _bad("CONNECTOR_NOT_FOUND", "connector not found", 404)
    return row["id"]


def _iso(value) -> str | None:
    return value.isoformat() + "Z" if value is not None else None


def _json(value):
    return json.loads(value) if isinstance(value, str | bytes) else value


def to_json(row: dict) -> dict:
    """The API view of a connector: header NAMES for secrets, never a value, never the ciphertext."""
    parts = urlsplit(row["url"])
    return {
        "id": row["id"], "identifier": row["identifier"], "name": row["name"], "url": row["url"],
        "host": parts.hostname, "auth_type": row["auth_type"], "status": row["status"],
        "server_info": _json(row["server_info"]), "protocol_version": row["protocol_version"],
        "last_connected_at": _iso(row["last_connected_at"]), "last_synced_at": _iso(row["last_synced_at"]),
        "last_error": row["last_error"], "synced": row["synced_revision"] == row["config_revision"],
        "public_headers": _json(row["public_headers"]) or {},
        "secret_header_names": _json(row["secret_header_names"]) or [],
        "has_secret": bool(row["has_secret"]), "tool_count": int(row["tool_count"]), "review_count": int(row["review_count"]),
        "enabled": row["enabled_value"] == "1",
    }


def list_connectors(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(_LIST_SQL + " ORDER BY mc.identifier")
        return [to_json(r) for r in cur.fetchall()]


def get_connector(conn, connector_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute(_LIST_SQL + " WHERE mc.id = %s", (connector_id,))
        row = cur.fetchone()
    if not row:
        raise _bad("CONNECTOR_NOT_FOUND", "connector not found", 404)
    return to_json(row)


def _log(action: str, connector: str, actor: str, fields: list[str] | None = None) -> None:
    """The admin change log (S12): the action, the connector, the actor and the NAMES of changed fields."""
    logger.info("connector %s", json.dumps({"action": action, "connector": connector, "actor": actor,
                                              "fields": sorted(fields or [])}))


# ---- writing ---------------------------------------------------------------------------------------------------


def create_connector(conn, body: dict, *, actor: str) -> dict:
    """Create a connector, switched on. The first sync is the
    caller's step. Only the master switch is set: each tool keeps its own, and stays off until it is enabled."""
    body = check_body(body)
    identifier = check_identifier(body.get("identifier"))
    _refuse_native(identifier, native_identities())
    name, url = check_name(body.get("name")), check_url(body.get("url"))
    public, secret = build_headers(body.get("auth_type"), body.get("headers"), body.get("bearer_token"))
    sealed, names = _seal(secret)
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM mcp_connector")
        if cur.fetchone()["n"] >= MAX_CONNECTORS:
            raise _bad("CONNECTOR_LIMIT", f"at most {MAX_CONNECTORS} connectors", 409, max=MAX_CONNECTORS)
        try:
            cur.execute(
                "INSERT INTO mcp_connector (identifier, name, url, auth_type, public_headers, secret_headers,"
                " secret_header_names) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (identifier, name, url, body["auth_type"], json.dumps(public), sealed, names))
        except Exception as exc:
            conn.rollback()
            if getattr(exc, "args", (None,))[0] == 1062:
                raise _bad("CONNECTOR_EXISTS", "a connector with this identifier exists", 409) from exc
            raise
        connector_id = cur.lastrowid
        cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted)"
                    " VALUES ('default', 0, %s, '1', 0) ON DUPLICATE KEY UPDATE value = '1'",
                    (f"tools/{identifier}/is_enabled",))
    conn.commit()
    _log("create", identifier, actor, ["identifier", "name", "url", "auth_type", *(["secret_headers"] if secret else [])])
    return get_connector(conn, connector_id)


def _lock(conn, connector_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM mcp_connector WHERE id = %s FOR UPDATE", (connector_id,))
        row = cur.fetchone()
    if not row:
        conn.rollback()
        raise _bad("CONNECTOR_NOT_FOUND", "connector not found", 404)
    return row


def _tool_names(cur, connector_id: int, identifier: str) -> list[str]:
    cur.execute("SELECT m.tool_name FROM module_tool m LEFT JOIN mcp_connector_tool t ON t.module_tool_id = m.id"
                " WHERE m.module = %s AND (m.tool_name = %s OR t.connector_id = %s)", (MODULE, identifier, connector_id))
    return [r["tool_name"] for r in cur.fetchall()]


def update_connector(conn, connector_id: int, body: dict, *, actor: str) -> dict:
    """Change a connector. ``config_revision`` +1 on any URL, auth or header write (it fences a sync and the clients).

    A change of origin clears the secrets, makes every tool of the connector "to review" and the snapshot pending (S11).
    """
    allowed = {"name", "url", "auth_type", "headers", "bearer_token"}
    body = check_body(body)
    if set(body) - allowed:
        raise _bad("CONNECTOR_UNKNOWN_FIELD", "the body has a field the server does not know")
    if "bearer_token" in body:  # any value: a token is written by the secrets route only, never silently dropped
        raise _bad("CONNECTOR_USE_SECRETS_ROUTE", "write secrets with the secrets route")
    row = _lock(conn, connector_id)
    try:
        changed: list[str] = []
        sets: dict[str, object] = {}
        if "name" in body:
            sets["name"] = check_name(body["name"])
            changed.append("name")
        origin_changed = False
        if "url" in body:
            url = check_url(body["url"])
            if url != row["url"]:
                origin_changed = origin(url) != origin(row["url"])
                sets["url"] = url
                changed.append("url")
        auth_type = body.get("auth_type", row["auth_type"])
        if "auth_type" in body or "headers" in body or "bearer_token" in body:
            current_public = _json(row["public_headers"]) or {}
            current_names = _json(row["secret_header_names"]) or []
            if "headers" in body:
                # A header list names the PUBLIC headers; a secret header is written only by `set_secrets`.
                entries = body["headers"]
                if not isinstance(entries, list) or len(entries) > MAX_HEADERS:
                    raise _bad("CONNECTOR_BAD_HEADER", f"headers is a list of at most {MAX_HEADERS}")
                if any(isinstance(e, dict) and e.get("secret") is True for e in entries) or "bearer_token" in body:
                    raise _bad("CONNECTOR_USE_SECRETS_ROUTE", "write secrets with the secrets route", 400)
                public, _ = build_headers("none", entries, None)
                moved = sorted(set(public) & set(current_names))
                if moved:
                    raise _bad("CONNECTOR_DUPLICATE_HEADER", "a header name appears twice", name=moved[0])
                if public != current_public:
                    sets["public_headers"] = json.dumps(public)
                    changed.append("public_headers")
            if "auth_type" in body:
                if auth_type not in AUTH_TYPES:
                    raise _bad("CONNECTOR_BAD_AUTH", "the auth type is none, bearer or headers")
                if auth_type != row["auth_type"]:
                    # The old secrets do not fit the new type: they are cleared, and `set_secrets` writes new ones.
                    sets["auth_type"] = auth_type
                    sets["secret_headers"], sets["secret_header_names"] = None, "[]"
                    changed += ["auth_type", "secret_headers"]
        if origin_changed and "secret_headers" not in sets:
            sets["secret_headers"], sets["secret_header_names"] = None, "[]"
            changed.append("secret_headers")
        if not sets:
            conn.rollback()
            return get_connector(conn, connector_id)
        revision_fields = {"url", "auth_type", "public_headers", "secret_headers"}
        pending = bool(revision_fields & set(sets))
        assignments = ", ".join(f"{k} = %s" for k in sets)
        # Any such write bumps the revision, so the gate waits for a sync of it. Only a new ORIGIN makes the snapshot
        # pending (`synced_revision` NULL): the sync then revokes every approval given in between.
        extra = (", config_revision = config_revision + 1" if pending else "") + (", synced_revision = NULL" if origin_changed else "")
        with conn.cursor() as cur:
            cur.execute(f"UPDATE mcp_connector SET {assignments}{extra} WHERE id = %s", (*sets.values(), connector_id))
            if origin_changed:
                _to_review(cur, connector_id, row["identifier"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    _log("update", row["identifier"], actor, changed)
    return get_connector(conn, connector_id)


def _to_review(cur, connector_id: int, identifier: str) -> None:
    """Every tool of the connector "to review" and its catalog ``revision`` +1, in the transaction of the origin change."""
    names = [n for n in _tool_names(cur, connector_id, identifier) if "__" in n]
    if names:
        cur.execute(f"UPDATE tool_catalog SET reviewed_hash = NULL, revision = revision + 1 WHERE source = %s"
                    f" AND tool_name IN ({', '.join(['%s'] * len(names))})", (SOURCE, *names))


def set_secrets(conn, connector_id: int, body: dict, *, actor: str) -> dict:
    """PUT secrets (write-only): replace every secret header and, for bearer, the token. Needs the secrets right."""
    body = check_body(body)
    row = _lock(conn, connector_id)
    try:
        public, secret = build_headers(row["auth_type"], body.get("headers"), body.get("bearer_token"))
        # The public headers stay as stored; a name may not exist in both sets.
        stored = _json(row["public_headers"]) or {}
        clash = sorted(set(secret) & set(stored))
        if clash:
            raise _bad("CONNECTOR_DUPLICATE_HEADER", "a header name appears twice", name=clash[0])
        if public:
            raise _bad("CONNECTOR_BAD_HEADER", "this route writes secret headers only")
        sealed, names = _seal(secret)
        with conn.cursor() as cur:
            cur.execute("UPDATE mcp_connector SET secret_headers = %s, secret_header_names = %s,"
                        " config_revision = config_revision + 1 WHERE id = %s",
                        (sealed, names, connector_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    _log("secret_change", row["identifier"], actor, ["secret_headers"])
    return get_connector(conn, connector_id)


def set_enabled(conn, connector_id: int, enabled: bool, *, actor: str) -> dict:
    """Switch the connector's master tool at the default scope. A tool still needs its own switch."""
    native = native_identities()  # one manifest scan, before the row lock (CODE-8)
    row = _lock(conn, connector_id)
    try:
        _refuse_native(row["identifier"], native)  # the switch is a key this connector may not own (SEC-7)
    except ConnectorError:
        conn.rollback()
        raise
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted)"
                    " VALUES ('default', 0, %s, %s, 0) ON DUPLICATE KEY UPDATE value = VALUES(value)",
                    (f"tools/{row['identifier']}/is_enabled", "1" if enabled else "0"))
    conn.commit()
    _log("enable" if enabled else "disable", row["identifier"], actor)
    return get_connector(conn, connector_id)


def delete_connector(conn, connector_id: int, *, actor: str) -> None:
    """Delete in ONE transaction: the connector (the cascade drops ``mcp_connector_tool``), the ``module_tool`` rows,
    every ``tools/<name>/is_enabled`` key at all scopes and the catalog rows (their label rows cascade). A new
    connector with the same identifier then starts clean. ``tool_invocation`` rows stay (D-MCP-GW-1)."""
    native = native_identities()  # one manifest scan, before the row lock (CODE-8)
    row = _lock(conn, connector_id)
    try:
        with conn.cursor() as cur:
            names = _tool_names(cur, connector_id, row["identifier"])
            cur.execute("DELETE FROM mcp_connector WHERE id = %s", (connector_id,))
            if names:
                marks = ", ".join(["%s"] * len(names))
                cur.execute(f"DELETE FROM module_tool WHERE module = %s AND tool_name IN ({marks})", (MODULE, *names))
                cur.execute(f"DELETE FROM tool_catalog WHERE source = %s AND tool_name IN ({marks})", (SOURCE, *names))
            # Only the keys this connector OWNS (SEC-7): a native tool with the same name keeps its own keys.
            owned = {n for n in {*names, row["identifier"]} if key_identity(n) not in native}
            keys = [f"tools/{n}/{leaf}" for n in owned for leaf in ("is_enabled", "sensitive")]
            if keys:
                cur.execute(f"DELETE FROM core_config_data WHERE path IN ({', '.join(['%s'] * len(keys))})", tuple(keys))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    _log("delete", row["identifier"], actor)


def delete_impact(conn, connector_id: int) -> dict:
    """What a delete removes, for the confirm: the tool count and the agent_views with an enabled tool."""
    row = get_connector(conn, connector_id)
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(DISTINCT d.scope_id) AS n FROM core_config_data d JOIN module_tool m"
                    " ON d.path = CONCAT('tools/', m.tool_name, '/is_enabled') LEFT JOIN mcp_connector_tool t"
                    " ON t.module_tool_id = m.id WHERE m.module = %s AND d.scope = 'agent_view' AND d.value = '1'"
                    " AND (m.tool_name = %s OR t.connector_id = %s)", (MODULE, row["identifier"], connector_id))
        views = cur.fetchone()["n"]
    return {"tool_count": row["tool_count"], "agent_views": int(views)}


# ---- discovery through the toolbox ------------------------------------------------------------------------------


@dataclass(frozen=True)
class DiscoveryResult:
    ok: bool
    code: str | None
    body: dict


def _admin_call(conn, action: str, connector_id: int, *, subject: str, timeout: float = 120.0) -> dict:
    """One call to the toolbox ``/admin/mcp_gateway/<action>`` with a viewless ``internal_rest`` capability."""
    url = f"{resolve_toolbox_url(conn)}/admin/mcp_gateway/{action}"
    try:
        with rest_capability(agent_view_id=None, subject_id=subject) as token:
            r = httpx.post(url, json={"connector_id": connector_id}, headers={"Authorization": f"Bearer {token}"},
                           timeout=timeout)
        body = r.json()
    except (httpx.HTTPError, ValueError):
        return {"ok": False, "code": "toolbox_unavailable"}
    if r.status_code != 200 or not isinstance(body, dict):
        return {"ok": False, "code": "toolbox_unavailable"}
    return body


def _status_of(conn, connector_id: int) -> tuple[str, str] | None:
    with conn.cursor() as cur:
        cur.execute("SELECT identifier, status FROM mcp_connector WHERE id = %s", (connector_id,))
        row = cur.fetchone()
    return (row["identifier"], row["status"]) if row else None


def apply_sync_result(conn, connector_id: int, old_status: str | None, result: dict, *, actor: str,
                      action: str = "sync") -> DiscoveryResult:
    """The one place that reacts to a discovery result (EVT-2): write the change log and dispatch
    ``connector_status_change_after`` when the status moved. Web, CLI and cron all call it. The toolbox has
    already written the status, so the status is read back."""
    state = _status_of(conn, connector_id)
    conn.commit()  # end the read snapshot: the next read must see the toolbox's write
    ok = result.get("ok") is True
    code = None if ok else str(result.get("code") or "connector_unavailable")
    if state is not None:
        identifier, new_status = state
        _log(action, identifier, actor, [] if ok else [f"error:{code}"])
        if old_status is not None and new_status != old_status:
            get_event_manager().dispatch("connector_status_change_after", ConnectorStatusChangeAfter(
                connector_id=connector_id, identifier=identifier, old=old_status, new=new_status, reason_code=code))
    return DiscoveryResult(ok=ok, code=code, body={k: v for k, v in result.items() if k not in ("ok", "code")})


def discover(conn, connector_id: int, action: str, *, actor: str) -> DiscoveryResult:
    """Run ``test`` or ``sync`` of one connector in the toolbox and apply the result."""
    before = _status_of(conn, connector_id)
    conn.commit()
    if before is None:
        raise _bad("CONNECTOR_NOT_FOUND", "connector not found", 404)
    result = _admin_call(conn, action, connector_id, subject=actor)
    return apply_sync_result(conn, connector_id, before[1], result, actor=actor, action=action)


def sync_all_enabled(conn, *, actor: str) -> list[tuple[str, DiscoveryResult]]:
    """The hourly cron: sync every ENABLED connector, one after the other."""
    with conn.cursor() as cur:
        cur.execute(_LIST_SQL + " ORDER BY mc.identifier")
        rows = [to_json(r) for r in cur.fetchall()]
    conn.commit()
    return [(c["identifier"], discover(conn, c["id"], "sync", actor=actor)) for c in rows if c["enabled"]]
