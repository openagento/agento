"""The tools a module declares: its ``module.json`` ``tools[]`` plus its ``module_tool`` rows.

A module opts in with ``"dynamic_tools": true``. Its rows are written at runtime (for example by
a sync), so they are read fresh from the DB on each call and never from the bootstrap cache.
A manifest that gets no row and holds no reserved name is returned unchanged.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
from collections.abc import Iterable

from .config_resolver import path_to_env_key
from .module_loader import ModuleManifest, import_class

logger = logging.getLogger(__name__)

# The framework's budget (SCL-1), equal to `MAX_DECLARED_TOOLS` in the toolbox's config-loader.js:
# the native tools plus the present rows of one read. It is the test policy's `MAX_STUBBED`: a
# discovered tool defaults to `stub-in-test` and every declared tool is in the policy's known set,
# so a snapshot that this read accepts can always become a test policy (`MAX_STUBBED` <= `MAX_KNOWN`).
MAX_DECLARED_TOOLS = 1000
_HASH = re.compile(r"[0-9a-f]{40}")
# SEC-9, as the toolbox's loadDynamicToolRows: the catalog approved the live hash byte for byte. The
# columns compare by their collation, under which a case or accent variant of a hex hash is equal.
APPROVED_SQL = ("CAST(c.contract_hash AS BINARY) = CAST(mt.contract_hash AS BINARY) "
                "AND CAST(c.reviewed_hash AS BINARY) = CAST(mt.contract_hash AS BINARY)")


def unreviewed_tools(conn) -> set[tuple[str, str]]:
    """``(source, tool_name)`` of the present ``module_tool`` rows whose LIVE contract the catalog has not approved (SEC-9).

    The explicit review state for the admin Tools page: a tool can be blocked for another reason
    (its connector waits for a sync) while its contract stays approved, and then it is not in this set.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT CONCAT('module:', mt.module) AS source, mt.tool_name FROM module_tool mt LEFT JOIN tool_catalog c "
                    "ON c.source = CONCAT('module:', mt.module) AND c.tool_name = mt.tool_name "
                    "WHERE mt.present = 1 AND NOT COALESCE(" + APPROVED_SQL + ", 0)")
        return {(r["source"], r["tool_name"]) for r in cur.fetchall()}


class DynamicTool(dict):
    """A tool built from a ``module_tool`` row.

    ``registrable``: the toolbox can list it, by the rule its registry applies: the catalog approved
    the live ``contract_hash`` and ``input_schema`` is a JSON object. A tool that is not registrable
    stays a declaration (a ``--test`` name, a known tool of the test policy), but it is never available.
    """


class ReservedTool(dict):
    """A manifest tool whose enablement key a connector row also holds. It never inherits that key.

    ``source`` is the manifest's own tool object, so a per-bootstrap cache keyed on the native tool
    objects does not change when a reservation does (CODE-5)."""

    def __init__(self, source: dict):
        super().__init__(source)
        self.source = source


def key_identity(name: str) -> str:
    """The identity of ``tools/<name>/is_enabled``: the ENV variable the config resolver reads for it.

    Two names with one identity share one switch (``GW`` and ``gw``, ``g-w`` and ``g_w``), so every
    name check of a switch compares identities, never spellings (TBX-2)."""
    return path_to_env_key(f"tools/{name}/is_enabled")


def _labels(raw: object) -> list[str] | None:
    """The labels of a row, or ``None`` when the stored value is not a JSON list of strings."""
    try:
        labels = json.loads(raw) if isinstance(raw, str | bytes) else raw
    except ValueError:
        return None
    return labels if isinstance(labels, list) and all(isinstance(x, str) for x in labels) else None


# The names of a `module_tool` row, as `CONNECTOR`/`TOOL_PART` in the toolbox's config-loader.js. A
# master switch is a connector identifier (plan §2). A callable row is `<requires>__<tool part>`: the
# tool part is a normalized remote name (plan §3), so it never starts with `_`, and `requires` alone
# names the connector (`gw___search` is a tool of `gw_`, never of `gw`). A full name has <= 50 chars.
_CONNECTOR = re.compile(r"(?!.*__)[a-z][a-z0-9_]{1,15}")
_TOOL_PART = re.compile(r"[a-z0-9][a-z0-9_]*")
MAX_TOOL_NAME = 50


def _is_master(name: str) -> bool:
    return _CONNECTOR.fullmatch(name) is not None


def _valid(row: dict, masters: set[tuple[str, str]]) -> bool:
    """SEC-9, TBX-2, the rule of ``parseDynamicRows`` in the toolbox's config-loader.js: the hash is
    40 hex chars (an empty hash is no approval), a master row is a connector identifier, and a callable
    row is ``<c>__<t>`` with ``requires == <c>``, a master row of its own module (``masters``). No other
    link counts: a native or another connector's master would open the row by its key."""
    name, requires = row["tool_name"], row["requires"]
    if not (isinstance(row["contract_hash"], str) and _HASH.fullmatch(row["contract_hash"])):
        return False
    if "__" not in name:
        return _is_master(name)
    return (isinstance(requires, str) and len(name) <= MAX_TOOL_NAME and name.startswith(f"{requires}__")
            and _TOOL_PART.fullmatch(name[len(requires) + 2:]) is not None and (row["module"], requires) in masters)


# Rows a reservation read may return: one per stored spelling of a wanted key.
_RESERVED_LIMIT = 1000


def reserved_names(conn, native: set[str]) -> set[str]:
    """The ``native`` names whose key (``key_identity``) a ``module_tool`` row of ANY module holds,
    present or not.

    A connector owns its master name until its rows are deleted, also while its module is
    disabled, so a native tool with that key never inherits the connector's key (TBX-2). The column is
    ``ascii_bin``, so a stored ``GW`` never equals ``gw``: the indexed ``tool_key`` column holds the
    stored name folded (case, ``-``, ``/``). The column pads, so ``gw `` matches ``gw``: the query
    returns every matching raw row, with no ``DISTINCT``, and the identities are compared here, byte by byte.
    """
    if not native:
        return set()
    wanted = sorted({key_identity(n).removeprefix("CONFIG__TOOLS__").removesuffix("__IS_ENABLED").lower()
                     for n in native})
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT tool_name FROM module_tool WHERE tool_key IN ({', '.join(['%s'] * len(wanted))}) LIMIT %s",
            (*wanted, _RESERVED_LIMIT + 1),
        )
        rows = cur.fetchall()
    if len(rows) > _RESERVED_LIMIT:  # a cut read could omit a reservation: fail closed (SEC-9, SCL-1)
        from .test_run import SnapshotTooLarge

        raise SnapshotTooLarge(f"more than {_RESERVED_LIMIT} module_tool names share a wanted key")
    held = {key_identity(r["tool_name"]) for r in rows}
    return {n for n in native if key_identity(n) in held}


def _read_rows(conn, opted: list[str], native_count: int) -> list[dict]:
    """The present rows of ``opted``, each with ``registrable`` and ``schema_object``. Over the budget
    is an error (SCL-1)."""
    from .test_run import SnapshotTooLarge

    budget = max(MAX_DECLARED_TOOLS - native_count, 0)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT mt.id, mt.module, mt.tool_name, mt.toolset, mt.description, mt.requires, mt.default_labels, "
            "mt.contract_hash, (JSON_TYPE(mt.input_schema) = 'OBJECT') AS schema_object, "
            "(JSON_TYPE(mt.input_schema) = 'OBJECT' AND " + APPROVED_SQL + ") AS registrable "
            "FROM module_tool mt LEFT JOIN tool_catalog c "
            "ON c.source = CONCAT('module:', mt.module) AND c.tool_name = mt.tool_name "
            f"WHERE mt.present = 1 AND mt.module IN ({', '.join(['%s'] * len(opted))}) "
            "ORDER BY mt.id LIMIT %s",
            (*opted, budget + 1),
        )
        rows = cur.fetchall()
    if len(rows) > budget:
        raise SnapshotTooLarge(f"more than {MAX_DECLARED_TOOLS} declared tools with the module_tool rows")
    return rows


def _gated(conn, manifests: list[ModuleManifest], rows: list[dict]) -> set[str]:
    """The names of ``rows`` the owning module's gate accepts: the Python twin of the toolbox per-call gate
    (di.json ``dynamic_tool_gates``), so availability and the registry apply one rule (SEC-9). A module with no
    gate accepts its rows. A gate that cannot load or raises accepts none: fail closed."""
    by_module = {m.name: m for m in manifests}
    accepted: set[str] = set()
    for module in sorted({r["module"] for r in rows}):
        module_rows = [r for r in rows if r["module"] == module]
        decls = by_module[module].provides.get("dynamic_tool_gates", []) if module in by_module else []
        names = {r["tool_name"] for r in module_rows}
        try:
            for decl in decls:
                names &= import_class(by_module[module].path, decl["class"])().accepted(conn, module_rows)
        except Exception as exc:
            logger.warning("dynamic tool gate of '%s' failed (%s): its tools are not available", module, type(exc).__name__)
            names = set()
        accepted |= names
    return accepted


def declared_tools(conn, manifests: Iterable[ModuleManifest]) -> list[ModuleManifest]:
    """``manifests``, each opted-in manifest with its present ``module_tool`` rows added to ``tools``.

    A manifest tool named like a ``module_tool`` row of any module is a master-name collision
    (TBX-2): it becomes a ``ReservedTool``, and the connector group (that row and the rows that
    require it) is left out. A row with a wrong shape is skipped.
    """
    manifests = list(manifests)
    native_tools = [t["name"] for m in manifests for t in m.tools if isinstance(t, dict) and "name" in t]
    native = set(native_tools)
    reserved = reserved_names(conn, native)
    for name in sorted(reserved):
        logger.warning("module_tool connector '%s' is blocked: a module.json declares that tool", name)
    opted = [m.name for m in manifests if m.dynamic_tools is True]
    rows = _read_rows(conn, opted, len(native_tools)) if opted else []
    gated = _gated(conn, manifests, rows)
    reserved_keys = {key_identity(n) for n in reserved}
    # A valid callable row requires its own connector, so `requires` is its group (PLN-3: never a
    # name prefix, which would sweep `gw___search` of `gw_` into the group of `gw`).
    rows = [r for r in rows if key_identity(r["tool_name"]) not in reserved_keys
            and not (isinstance(r["requires"], str) and key_identity(r["requires"]) in reserved_keys)]
    # PLN-3: a master counts only after its own row passed, so a child of a malformed master is no row.
    # `schema_object` is the shape alone: a pending master still counts, a master with a bad schema not.
    masters = {(r["module"], r["tool_name"]) for r in rows
               if "__" not in r["tool_name"] and r["schema_object"] == 1
               and _labels(r["default_labels"]) is not None and _valid(r, set())}
    by_module: dict[str, list[dict]] = {}
    for r in rows:
        name = r["tool_name"]
        labels = _labels(r["default_labels"])
        if labels is None or not _valid(r, masters):
            logger.warning("module_tool row '%s' is skipped: a column has a wrong shape", name)
            continue
        by_module.setdefault(r["module"], []).append(DynamicTool(
            name=name, toolset=r["toolset"], description=r["description"],
            requires=r["requires"], labels=labels, registrable=r["registrable"] == 1 and name in gated,
            # The declaration this tool resolved to: a frozen test policy binds a real call to it (SEC-9).
            module_tool_id=r["id"], contract_hash=r["contract_hash"],
        ))
    holders = {m.name for m in manifests for t in m.tools if isinstance(t, dict) and t.get("name") in reserved}

    def merged(m: ModuleManifest) -> ModuleManifest:
        if m.name not in by_module and m.name not in holders:
            return m
        tools = [ReservedTool(t) if isinstance(t, dict) and t.get("name") in reserved else t for t in m.tools]
        return dataclasses.replace(m, tools=[*tools, *by_module.get(m.name, ())])

    return [merged(m) for m in manifests]
