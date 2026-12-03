"""Module config resolution with 3-level fallback.

Mirrors the Node.js config-loader.js logic:
  1. ENV: CONFIG__{MODULE}__{FIELD}  (uppercase, hyphens -> underscores)
  2. DB:  core_config_data at path {module}/{field}
  3. config.json defaults in module directory

For tool fields the path includes "tools":
  ENV: CONFIG__{MODULE}__TOOLS__{TOOL}__{FIELD}
  DB:  {module}/tools/{tool}/{field}
"""
from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config_schema import (
    ToolboxOnlyConfigError,
    env_allowed,
    is_toolbox_only,
    numeric_bound_error,
)
from .encryptor import get_encryptor

logger = logging.getLogger(__name__)


@dataclass
class ResolvedValue:
    """A config value with its resolution source."""

    value: Any
    source: str  # "env", "db", "config.json", or "none"


def load_db_overrides(conn, *, strict: bool = False) -> dict[str, tuple[str, bool]]:
    """Batch-load all core_config_data rows into {path: (value, encrypted)}.

    Returns empty dict if conn is None or query fails; with ``strict`` a failed query raises.
    """
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT path, value, encrypted FROM core_config_data "
                "WHERE scope = 'default' AND scope_id = 0"
            )
            rows = cur.fetchall()
        result = {}
        for row in rows:
            if isinstance(row, dict):
                result[row["path"]] = (row["value"], bool(row["encrypted"]))
            else:
                result[row[0]] = (row[1], bool(row[2]))
        return result
    except Exception as exc:
        if strict:
            raise
        # The class only: a traceback or message of a DB error can carry the query or a value (SEC-6).
        logger.warning("Failed to load core_config_data overrides: %s", type(exc).__name__)
        return {}


_config_defaults_cache: dict[Path, tuple[float, dict]] = {}


def read_config_defaults(module_path: Path, *, strict: bool = False) -> dict:
    """Read config.json from a module directory. Returns empty dict if absent.

    Cached by mtime: re-reads only when the file changes (so ``app/code``
    hot-reload still applies). Callers treat the returned dict as read-only.

    ``strict``: an absent file still gives ``{}`` (no defaults), but a file that cannot be read or
    parsed, or is not a JSON object, raises instead of hiding behind an empty dict (SEC-9).
    """
    config_path = module_path / "config.json"
    try:
        status = config_path.stat()
    except FileNotFoundError:
        return {}
    except OSError:
        if strict:
            raise
        return {}
    if not stat.S_ISREG(status.st_mode):
        if strict:
            raise OSError(f"{config_path} is not a regular file")
        return {}
    mtime = status.st_mtime

    cached = _config_defaults_cache.get(config_path)
    if cached is not None and cached[0] == mtime:
        return cached[1]

    try:
        data = json.loads(config_path.read_text())
        if strict and not isinstance(data, dict):
            raise ValueError("config.json is not a JSON object")
    except (ValueError, OSError) as exc:
        if strict:
            raise
        logger.warning("Failed to read %s: %s", config_path, exc)
        return {}

    if isinstance(data, dict):  # a non-object is never cached, so a strict read after a lenient one still sees it
        _config_defaults_cache[config_path] = (mtime, data)
    return data


def _literal_config_defaults() -> dict:
    """Every enabled module's ``config.json``, merged in manifest order.

    Mirrors the toolbox's ``loadConfigDefaults()``, which merges every module's
    ``config.json`` with ``Object.assign`` and looks a path up verbatim — so the
    LAST declaring module wins, and this must too. Needed for keys whose first
    segment is not a module name, notably ``tools/<name>/is_enabled``, which
    ``_parse_config_path`` reads as module ``tools`` and can never resolve.
    Without this, ``tool:list`` and the admin Tools screen report a live
    first-class tool as disabled.
    """
    from .bootstrap import get_manifests

    merged: dict = {}
    for manifest in get_manifests():
        merged.update(read_config_defaults(manifest.path))
    return merged


def _coerce_type(value: str, field_type: str) -> Any:
    """Coerce a string value to the declared field type."""
    if field_type == "integer":
        return int(value)
    if field_type == "number":
        # Without this branch an ENV or DB value stays a `str` while the same field's
        # `config.json` default arrives as a float, so one field has two types depending
        # on which source answered.
        return float(value)
    if field_type == "boolean":
        return value.lower() in ("1", "true", "yes")
    if field_type == "json":
        return json.loads(value)
    # string, obscure -> return as-is
    return value


def _env_key(module_name: str, field_name: str) -> str:
    """Build ENV var name: CONFIG__{MODULE}__{FIELD}.

    Uppercased, with ``-`` → ``_`` and ``/`` → ``__`` so slash-keyed schema
    fields (e.g. ``identity/ssh_private_key``) produce valid POSIX env names.
    """
    return f"CONFIG__{module_name}__{field_name}".upper().replace("-", "_").replace("/", "__")


def _env_key_tool(module_name: str, tool_name: str, field_name: str) -> str:
    """Build ENV var name for tool field."""
    return (
        f"CONFIG__{module_name}__TOOLS__{tool_name}__{field_name}"
        .upper().replace("-", "_").replace("/", "__")
    )


def path_to_env_key(path: str) -> str:
    """Map a DB config path to its CONFIG__* env-var name.

    ``agent_view/provider`` -> ``CONFIG__AGENT_VIEW__PROVIDER``;
    slash-keyed fields (e.g. ``agent_view/identity/ssh_private_key``) and tool
    paths (``mod/tools/tool/field``) are handled via ``_parse_config_path``.
    """
    from .core_config import _parse_config_path

    parsed = _parse_config_path(path)
    if parsed is None:
        module_name = path.partition("/")[0]
        return f"CONFIG__{module_name}".upper().replace("-", "_")
    module_name, tool_name, field_name = parsed
    if tool_name is not None:
        return _env_key_tool(module_name, tool_name, field_name)
    return _env_key(module_name, field_name)


def env_key_to_path(env_key: str) -> str:
    """Inverse of ``path_to_env_key``: ``CONFIG__*`` env var name -> config path.

    ``CONFIG__AGENT_VIEW__CODEX__APPROVAL_MODE`` -> ``agent_view/codex/approval_mode``.
    Generic — no module/agent-specific knowledge. Path segments must not contain
    hyphens (``path_to_env_key`` folds ``-`` and the ``/`` separator differently,
    so only the ``__``->``/`` mapping is reversible); no config key uses hyphens.
    """
    return env_key.removeprefix("CONFIG__").lower().replace("__", "/")


def _db_path(module_name: str, field_name: str) -> str:
    """Build DB path: {module}/{field}, hyphens -> underscores."""
    return f"{module_name}/{field_name}".replace("-", "_")


def _db_path_tool(module_name: str, tool_name: str, field_name: str) -> str:
    """Build DB path for tool field."""
    return f"{module_name}/tools/{tool_name}/{field_name}".replace("-", "_")


class DecryptError(Exception):
    """A DB override exists but could not be decrypted.

    Carries the config PATH only — never the ciphertext and never the partially
    decrypted value, both of which would end up in a log line or a traceback.
    """

    def __init__(self, path: str):
        super().__init__(f"could not decrypt the stored value for {path!r}")
        self.path = path


def _resolve_from_db(
    db_path: str,
    db_overrides: dict[str, tuple[str, bool]],
    strict: bool = False,
) -> tuple[str | None, bool]:
    """Look up a DB override. Returns (value_or_None, found).

    ``strict`` raises ``DecryptError`` instead of reporting "not found" when a
    row exists and cannot be decrypted. A caller that is *diagnosing* stored
    config needs the two cases distinguished; a caller that is merely *reading*
    config wants the lenient fallback, which is why this is opt-in.
    """
    override = db_overrides.get(db_path)
    if override is None:
        return None, False
    value, encrypted = override
    if encrypted:
        try:
            return get_encryptor().decrypt(value), True
        except Exception as exc:
            # The class only: the text or traceback of a decrypt error can carry key or value bytes (SEC-6).
            logger.error("Failed to decrypt %s: %s", db_path, type(exc).__name__)
            if strict:
                raise DecryptError(db_path) from None
            return None, False
    return value, True


class MissingBoundedDefault(RuntimeError):
    """A bounded field has no ``config.json`` value to fall back to.

    Serving an unbounded value instead would be the one thing the bound exists to
    prevent, so resolution fails closed (SEC-9).
    """


_REJECT = object()


def _is_bounded(field_schema: dict) -> bool:
    return field_schema.get("min") is not None or field_schema.get("max") is not None


def _checked_dynamic(
    module_name: str, field_name: str, field_schema: dict, raw: str, source: str
) -> Any:
    """Coerce an ENV/DB value and check the field's declared bounds (PRD E3-E5 §3.3).

    Returns ``_REJECT`` when the value is unparseable, the wrong type, or outside the
    range: nothing validated it, so it is not served. Only the two DYNAMIC sources go
    through here - the ``config.json`` default is validated statically by
    ``module:validate``, which is what makes it safe to fall back to.
    """
    field_type = field_schema.get("type", "string")
    bounded = _is_bounded(field_schema)
    # Conversion first: a bound compares numbers, and "abc" is out of every range.
    try:
        value = _coerce_type(raw, field_type)
    except (TypeError, ValueError):
        if not bounded:
            raise
        logger.warning(
            "Ignoring %s value for %s/%s: not a valid %s", source, module_name, field_name, field_type
        )
        return _REJECT
    if bounded:
        error = numeric_bound_error(field_name, field_schema, value)
        if error is not None:
            logger.warning("Ignoring %s value for %s/%s: %s", source, module_name, field_name, error)
            return _REJECT
    return value


def resolve_field(
    module_name: str,
    field_name: str,
    field_schema: dict,
    config_defaults: dict,
    db_overrides: dict[str, tuple[str, bool]],
    strict: bool = False,
) -> ResolvedValue:
    """Resolve a single module config field using 3-level fallback. ``strict``: a stored value that
    cannot be decrypted raises ``DecryptError`` instead of falling through (SEC-9)."""

    # 0. Only the toolbox may hold this value. Return BEFORE the ENV read and before the
    # DB read, so neither os.environ nor the decryptor is ever touched for it.
    if is_toolbox_only(field_schema):
        return ResolvedValue(value=None, source="toolbox_only")

    # 1. ENV var (highest priority), unless the field opted out of the ENV source
    rejected = False
    if env_allowed(field_schema):
        env_val = os.environ.get(_env_key(module_name, field_name))
        if env_val is not None:
            value = _checked_dynamic(module_name, field_name, field_schema, env_val, "env")
            if value is not _REJECT:
                return ResolvedValue(value=value, source="env")
            # A rejected ENV value does not hand the field to the DB row below it: the
            # only value known good is the config.json default.
            rejected = True

    # 2. DB override
    if not rejected:
        db_val, found = _resolve_from_db(
            _db_path(module_name, field_name), db_overrides, strict
        )
        if found and db_val is not None:
            value = _checked_dynamic(module_name, field_name, field_schema, db_val, "db")
            if value is not _REJECT:
                return ResolvedValue(value=value, source="db")

    # 3. config.json default
    cfg_val = config_defaults.get(field_name)
    if cfg_val is not None:
        return ResolvedValue(value=cfg_val, source="config.json")

    if _is_bounded(field_schema):
        raise MissingBoundedDefault(
            f"{module_name}/{field_name} declares a bound but config.json has no default"
        )
    return ResolvedValue(value=None, source="none")


def resolve_tool_field(
    module_name: str,
    tool_name: str,
    field_name: str,
    field_schema: dict,
    config_defaults: dict,
    db_overrides: dict[str, tuple[str, bool]],
) -> ResolvedValue:
    """Resolve a single tool config field using 3-level fallback.

    Matches Node.js config-loader.js resolveField() exactly.
    """
    field_type = field_schema.get("type", "string")

    # 1. ENV var
    env_val = os.environ.get(_env_key_tool(module_name, tool_name, field_name))
    if env_val is not None:
        return ResolvedValue(value=_coerce_type(env_val, field_type), source="env")

    # 2. DB override
    db_val, found = _resolve_from_db(
        _db_path_tool(module_name, tool_name, field_name), db_overrides
    )
    if found and db_val is not None:
        return ResolvedValue(value=_coerce_type(db_val, field_type), source="db")

    # 3. config.json default (nested under tools/tool_name/field_name)
    cfg_val = config_defaults.get("tools", {}).get(tool_name, {}).get(field_name)
    if cfg_val is not None:
        return ResolvedValue(value=cfg_val, source="config.json")

    return ResolvedValue(value=None, source="none")


def resolve_module_config(
    manifest,
    config_defaults: dict,
    db_overrides: dict[str, tuple[str, bool]],
) -> dict[str, Any]:
    """Resolve all config fields declared in a module manifest.

    Returns {field_name: resolved_value}.
    """
    result = {}
    for field_name, field_schema in manifest.config.items():
        resolved = resolve_field(
            manifest.name, field_name, field_schema, config_defaults, db_overrides
        )
        result[field_name] = resolved.value
    return result


def resolve_module_config_with_sources(
    manifest,
    config_defaults: dict,
    db_overrides: dict[str, tuple[str, bool]],
) -> dict[str, ResolvedValue]:
    """Resolve all config fields with source information (for config:list display)."""
    result = {}
    for field_name, field_schema in manifest.config.items():
        result[field_name] = resolve_field(
            manifest.name, field_name, field_schema, config_defaults, db_overrides
        )
    return result


class ScopedConfigService:
    """The single ENV -> DB -> config.json config resolver.

    One instance per (scope, scope_id). DB overrides are pre-merged once at
    construction via ``build_scoped_overrides`` (agent_view -> workspace ->
    default), so every read shares the same scope chain. ENV always wins;
    config.json is the final fallback.

    Use ``.get(path)`` for raw-string reads (runtime provider/model, tool
    flags), ``.get_module(name)`` for a fully-resolved+coerced module config,
    and ``.resolve_field_with_source(...)`` for display (admin/CLI). ``.overrides``
    exposes the raw merged dict for dict-indexing consumers.
    """

    # The merged config.json, read at the first fallback: one stat per module per instance,
    # not per get (SCL-1: a claim resolves every tool's flag).
    _literal_defaults: dict | None = None

    def __init__(self, conn, scope: str = "default", scope_id: int = 0, workspace_id: int | None = None,
                 *, strict: bool = False):
        """Build a resolver for a (scope, scope_id).

        When ``scope`` is agent_view, pass ``workspace_id`` if already known to
        skip the ``agent_view -> workspace`` lookup query. ``strict`` raises when a
        scope level cannot be read (a failed query, an agent_view that does not exist)
        instead of resolving without it: for a security gate, "unreadable" must never
        become "unset" and let a less specific level answer.
        """
        from .scoped_config import (
            Scope,
            build_scoped_overrides,
            load_scoped_db_overrides,
        )

        self._conn = conn
        self._scope = scope
        self._scope_id = scope_id

        agent_view_id = None
        if scope == Scope.AGENT_VIEW:
            agent_view_id = scope_id
            if workspace_id is None:
                workspace_id = self._resolve_workspace_id(conn, scope_id, strict=strict)
        elif scope == Scope.WORKSPACE:
            workspace_id = scope_id

        self._overrides = build_scoped_overrides(
            conn, agent_view_id=agent_view_id, workspace_id=workspace_id, strict=strict
        )
        # Rows set at exactly this (scope, scope_id) — for db:inherited detection.
        self._scope_overrides = load_scoped_db_overrides(conn, scope, scope_id, strict=strict)

    @staticmethod
    def _resolve_workspace_id(conn, agent_view_id: int, *, strict: bool = False) -> int | None:
        if conn is None:
            if strict:
                raise RuntimeError("no database connection")
            return None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT workspace_id FROM agent_view WHERE id = %s", (agent_view_id,)
                )
                row = cur.fetchone()
                if row:
                    return row["workspace_id"] if isinstance(row, dict) else row[0]
        except Exception:
            if strict:
                raise
            logger.warning("Failed to resolve workspace_id for agent_view_id=%s", agent_view_id)
        if strict:
            raise LookupError(f"agent_view {agent_view_id} not found")
        return None

    @property
    def overrides(self) -> dict[str, tuple[str, bool]]:
        """The raw merged DB overrides ({path: (value, encrypted)})."""
        return self._overrides

    def get(self, path: str, *, strict: bool = False) -> str | None:
        """Resolve a raw string value: ENV -> merged DB -> config.json (no type coercion).

        ``strict=True`` raises ``DecryptError`` when a DB row for ``path`` exists
        and cannot be decrypted, instead of falling through to ``config.json``.
        Use it wherever the answer "not set" would be a misdiagnosis.
        """
        field_schema = self._field_schema(path)
        # RAISE rather than return None: "you may not read this" and "it is not configured"
        # are different answers, and a caller that cannot tell them apart fails open.
        if is_toolbox_only(field_schema):
            raise ToolboxOnlyConfigError(
                f"{path} is toolbox_only — only the toolbox may resolve it. Python must not "
                f"read or decrypt this value."
            )

        if env_allowed(field_schema):
            env_val = os.environ.get(path_to_env_key(path))
            if env_val is not None:
                return env_val

        db_path = path.replace("-", "_")
        # Last backstop for a process that has not completed a single bootstrap: no live
        # manifests AND nothing remembered means the security metadata of every field is
        # unknown, so an ENCRYPTED value (the storage form of every secret) is refused
        # rather than decrypted on a guess. A plaintext row is not a secret and still
        # resolves, so ordinary config reads are unaffected.
        if not field_schema and self._encrypted_value_without_schema(db_path):
            raise ToolboxOnlyConfigError(
                f"{path} is stored encrypted and no module schema is loaded — refusing to "
                f"decrypt a value whose access metadata cannot be read."
            )
        db_val, found = _resolve_from_db(db_path, self._overrides, strict=strict)
        if found and db_val is not None:
            return db_val

        return self._resolve_config_json(path)

    def _encrypted_value_without_schema(self, db_path: str) -> bool:
        """True when the value is encrypted and NO module schema is loaded at all."""
        from .bootstrap import get_manifests

        override = self._overrides.get(db_path)
        if not override or not override[1]:
            return False
        try:
            return not get_manifests()
        except Exception:
            return True

    def _field_schema(self, path: str) -> dict:
        """The system.json schema for a config path, or {} when there is none.

        Falls back to the sticky restricted-field registry whenever the live manifests
        cannot answer — an empty registry (a re-bootstrap that failed part-way), a module
        that is no longer enabled, or a lookup that raised. Security metadata absent is
        NOT the same as "unrestricted": without this fallback a failed reload makes
        `access: "toolbox_only"` fail open and Python decrypts the secret.
        """
        from .bootstrap import get_manifests
        from .config_schema import restricted_schema

        module_name, _, field_name = path.partition("/")
        if field_name:
            try:
                manifests = get_manifests()
            except Exception:
                manifests = []
            for manifest in manifests or []:
                if manifest.name == module_name:
                    schema = (manifest.config or {}).get(field_name)
                    if isinstance(schema, dict):
                        return schema
                    break
        return restricted_schema(path) or {}

    def is_set_at_scope(self, path: str) -> bool:
        """True if a row for ``path`` exists at exactly this (scope, scope_id).

        Used to distinguish a locally-set value from one inherited up the scope
        chain. Matches DB keys verbatim (no dash normalization), so it is safe for
        paths whose segments contain dashes (e.g. ``skill/git-workflow/is_enabled``).
        """
        return path in self._scope_overrides

    def resolve_all(self) -> dict[str, str]:
        """The full effective config, each path resolved ENV -> DB -> config.json.

        Keys = the union of DB override keys (this scope chain), ``CONFIG__*`` env
        keys (reverse-mapped), and every declared module config field (so a
        config.json-only default with no DB/ENV row is still surfaced). Generic —
        no module/agent-specific paths. Tool-field config.json-only defaults are
        out of scope (toolbox-side, never materialized); tool DB/ENV overrides are
        still included as keys.
        """
        from .bootstrap import get_manifests

        paths = set(self._overrides)
        paths |= {
            env_key_to_path(k) for k in os.environ if k.startswith("CONFIG__")
        }
        for m in get_manifests():
            paths.update(f"{m.name}/{field}" for field in m.config)
        # A toolbox_only path is skipped, never resolved: `get()` RAISES on one (a direct read is a
        # bug), but a bulk walk over every declared field is not a read of that field — the builder
        # calls this on every run. Absent == "not Python's to know", same as an unset value.
        resolved: dict[str, str] = {}
        for p in paths:
            if is_toolbox_only(self._field_schema(p)):
                continue
            try:
                value = self.get(p)
            except ToolboxOnlyConfigError:
                # Same rule as a declared toolbox_only field: a value Python may not read is
                # ABSENT from the materialized config, never guessed at and never decrypted.
                continue
            if value is not None:
                resolved[p] = value
        return resolved

    def get_module(self, module_name: str, *, include_obscure: bool = True):
        """Resolve a module's full config (coerced); typed dataclass if declared.

        ``include_obscure=False`` skips ``obscure`` (secret) fields entirely — they
        are left ``None`` and their encrypted DB value is never decrypted. A caller
        that only needs the non-secret fields (e.g. the consumer resolving config for
        prompt generation, outside the toolbox boundary) uses this so scoped
        credentials are not decrypted in a process that has no business holding them.
        """
        from .bootstrap import get_manifests
        from .module_loader import import_class

        manifest = next((m for m in get_manifests() if m.name == module_name), None)
        if manifest is None:
            return None

        config_defaults = read_config_defaults(manifest.path)
        resolved = {
            field_name: (
                None
                if not include_obscure and field_schema.get("type") == "obscure"
                else resolve_field(
                    module_name, field_name, field_schema, config_defaults, self._overrides
                ).value
            )
            for field_name, field_schema in manifest.config.items()
        }

        config_class_path = manifest.provides.get("config_class")
        if config_class_path:
            try:
                cls = import_class(manifest.path, config_class_path)
                return cls.from_dict(resolved)
            except Exception as exc:  # the class only: the error can quote a resolved value (SEC-6)
                logger.error(
                    "Failed to load config_class %r from module %s, using dict: %s",
                    config_class_path, module_name, type(exc).__name__,
                )
        return resolved

    def resolve_field_with_source(
        self, module_name: str, field_name: str, field_schema: dict, config_defaults: dict
    ) -> tuple[ResolvedValue, bool]:
        """Resolve a module field, returning (ResolvedValue, inherited).

        ``inherited`` is True when the value came from the DB but was set at a
        parent scope, not the requested scope.
        """
        rv = resolve_field(module_name, field_name, field_schema, config_defaults, self._overrides)
        inherited = self._is_inherited(rv, _db_path(module_name, field_name))
        return rv, inherited

    def resolve_tool_field_with_source(
        self,
        module_name: str,
        tool_name: str,
        field_name: str,
        field_schema: dict,
        config_defaults: dict,
    ) -> tuple[ResolvedValue, bool]:
        """Tool-field variant of ``resolve_field_with_source``."""
        rv = resolve_tool_field(
            module_name, tool_name, field_name, field_schema, config_defaults, self._overrides
        )
        inherited = self._is_inherited(rv, _db_path_tool(module_name, tool_name, field_name))
        return rv, inherited

    def _is_inherited(self, rv: ResolvedValue, db_path: str) -> bool:
        from .scoped_config import Scope

        return (
            rv.source == "db"
            and self._scope != Scope.DEFAULT
            and db_path not in self._scope_overrides
        )

    def _resolve_config_json(self, path: str) -> str | None:
        val = self._resolve_module_config_json(path)
        if val is not None:
            return val
        if self._literal_defaults is None:
            self._literal_defaults = _literal_config_defaults()
        literal = self._literal_defaults.get(path)
        return str(literal) if literal is not None else None

    def _resolve_module_config_json(self, path: str) -> str | None:
        from .bootstrap import get_manifests
        from .core_config import _parse_config_path

        parsed = _parse_config_path(path)
        if parsed is None:
            return None
        module_name, tool_name, field_name = parsed

        module_path = next(
            (m.path for m in get_manifests() if m.name == module_name), None
        )
        if module_path is None:
            return None

        defaults = read_config_defaults(module_path)
        if not defaults:
            return None

        if tool_name is not None:
            val = defaults.get("tools", {}).get(tool_name, {}).get(field_name)
        else:
            val = defaults.get(field_name)
        return str(val) if val is not None else None
