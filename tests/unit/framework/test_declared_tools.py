"""``declared_tools``: manifest tools plus ``module_tool`` rows of opted-in modules (D-MCP-GW-1)."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from agento.framework.declared_tools import ReservedTool, declared_tools
from agento.framework.module_loader import ModuleManifest, parse_module_dir
from agento.framework.module_validator import validate_module


def _manifest(name, tools=(), dynamic=False):
    return ModuleManifest(name=name, version="1", description="d", path=Path("/x"),
                          tools=list(tools), dynamic_tools=dynamic)


def _row(module, name, **extra):
    return {"id": abs(hash((module, name))) % 100000 + 1, "module": module, "tool_name": name, "toolset": "ts", "description": "desc", "requires": "gw",
            "default_labels": json.dumps(["private-data"]), "contract_hash": "a" * 40, "registrable": 1,
            "schema_object": 1, **extra}


_MASTER = _row("gw", "gw", requires=None)  # the master switch of connector `gw`: its rows require it


class _Conn:
    """Returns the rows a test holds NOW, so a change between two calls is visible."""

    def __init__(self, rows):
        self.rows, self.queries = rows, []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.queries.append((sql, params))

    def fetchall(self):
        return list(self.rows)


def test_native_only_reads_only_the_reservations_and_keeps_the_objects():
    manifests = [_manifest("a", [{"name": "a_tool"}])]
    conn = _Conn([])
    assert declared_tools(conn, manifests)[0] is manifests[0]
    [(sql, params)] = conn.queries
    assert "FROM module_tool WHERE" in sql and params == ("a_tool", 1001)


def test_rows_of_an_opted_in_module_are_merged_after_the_manifest_tools():
    native = {"name": "n", "toolset": "ts"}
    out = declared_tools(_Conn([_MASTER, _row("gw", "gw__one")]), [_manifest("gw", [native], dynamic=True)])
    assert [t["name"] for t in out[0].tools] == ["n", "gw", "gw__one"]
    dyn = out[0].tools[2]
    assert (dyn["toolset"], dyn["requires"], dyn["labels"], dyn["registrable"]) == (
        "ts", "gw", ["private-data"], True)


def test_a_module_without_the_opt_in_gets_no_rows():
    conn = _Conn([_row("a", "gw__one")])
    manifests = [_manifest("a", [{"name": "a_tool"}])]
    assert declared_tools(conn, manifests)[0].tools == [{"name": "a_tool"}]
    assert not any("present = 1" in sql for sql, _ in conn.queries)


def test_a_disabled_connector_module_keeps_its_master_name():
    """TBX-2: the reservation reads rows of ANY module, so disabling the connector's module does not
    hand its `1` to a native tool of the same name. Only deleting the rows releases the name."""
    from agento.framework.tool_enablement import is_effective, requires_map

    manifests = [_manifest("core", [{"name": "gw"}])]  # the connector module "gw" is disabled
    conn = _Conn([_row("gw", "gw", requires=None)])
    requires = requires_map(declared_tools(conn, manifests))
    assert is_effective("gw", requires, lambda name: True) is False
    conn.rows.clear()  # the connector is deleted
    assert is_effective("gw", requires_map(declared_tools(conn, manifests)), lambda name: True) is True


def test_the_read_is_fresh_on_every_call():
    conn = _Conn([_MASTER, _row("gw", "gw__one")])
    manifests = [_manifest("gw", dynamic=True)]
    assert len(declared_tools(conn, manifests)[0].tools) == 2
    conn.rows.append(_row("gw", "gw__two"))
    assert len(declared_tools(conn, manifests)[0].tools) == 3


def test_only_present_rows_of_the_opted_in_modules_are_asked_for():
    conn = _Conn([])
    declared_tools(conn, [_manifest("gw", dynamic=True), _manifest("other")])
    [(_sql, params)] = [q for q in conn.queries if "present = 1" in q[0]]
    assert params[:-1] == ("gw",)


@pytest.mark.parametrize("native_in", ["same", "other"])
def test_a_master_name_collision_blocks_the_whole_connector_group(caplog, native_in):
    """TBX-2: the connector rows and the native tool of that name never share a key."""
    native = {"name": "gw", "toolset": "ts"}
    manifests = [_manifest("gw", [native] if native_in == "same" else [], dynamic=True),
                 _manifest("core", [native] if native_in == "other" else [])]
    rows = [_row("gw", "gw", requires=None), _row("gw", "gw__one"), _row("gw", "gw__two", requires="gw"),
            _row("gw", "zz", requires=None), _row("gw", "zz__a", requires="zz")]
    with caplog.at_level(logging.WARNING):
        out = declared_tools(_Conn(rows), manifests)
    assert [t["name"] for m in out for t in m.tools if m.name == "gw" and t.get("name") != "gw"] == ["zz", "zz__a"]
    [kept] = [t for m in out for t in m.tools if t["name"] == "gw"]
    assert isinstance(kept, ReservedTool) and kept["toolset"] == "ts"
    assert "gw" in caplog.text


def test_a_reserved_native_tool_is_not_effective_even_when_the_connector_key_is_on():
    from agento.framework.tool_enablement import is_effective, requires_map

    manifests = declared_tools(_Conn([_row("gw", "gw", requires=None), _row("gw", "gw__one")]),
                               [_manifest("gw", [{"name": "gw"}, {"name": "other"}], dynamic=True)])
    requires = requires_map(manifests)
    assert is_effective("gw", requires, lambda name: True) is False
    assert is_effective("other", requires, lambda name: True) is True


@pytest.mark.parametrize("bad", ["null", '{"a": 1}', "not json", "[1]", '"text"'])
def test_a_row_with_a_wrong_default_labels_shape_is_skipped_and_the_rest_survive(caplog, bad):
    manifests = [_manifest("gw", dynamic=True)]
    with caplog.at_level(logging.WARNING):
        out = declared_tools(_Conn([_MASTER, _row("gw", "gw__bad", default_labels=bad), _row("gw", "gw__ok")]),
                             manifests)
    assert [t["name"] for t in out[0].tools] == ["gw", "gw__ok"]
    assert "gw__bad" in caplog.text


def test_a_manifest_cannot_pin_the_contract_hash_of_its_own_tool(tmp_path):
    """CODE-5: the catalog computes a manifest tool's review fingerprint itself."""
    from agento.framework.tool_catalog import manifest_entries

    def entry(tool):
        m = ModuleManifest(name="gw", version="1", description="d", path=tmp_path, tools=[tool], dynamic_tools=True)
        return manifest_entries([m], {})[0].contract_hash

    plain = {"name": "native", "toolset": "ts", "description": "d"}
    assert entry({**plain, "contract_hash": "f" * 40}) == entry(plain) != "f" * 40


def test_the_python_catalog_sync_reads_no_module_tool_row(tmp_path):
    """PLN-3 (plan §4): discovery owns a dynamic tool's catalog contract and presence. The Python sync
    neither reads the declarations nor reads a catalog row that a `module_tool` row declares."""
    from unittest.mock import patch

    from agento.framework.tool_catalog import sync_enabled_modules

    conn = _CatalogConn([_row("gw", "gw__one")], [])
    conn.commit = conn.rollback = lambda: None
    conn.rowcount = 1
    with patch("agento.framework.module_discovery.scan_all_modules",
               return_value=[ModuleManifest(name="gw", version="1", description="d", path=tmp_path,
                                            tools=[{"name": "gw_native"}], dynamic_tools=True)]), \
         patch("agento.framework.module_status.filter_enabled", side_effect=lambda ms: ms), \
         patch("agento.framework.tool_catalog.review_fingerprints", return_value={}):
        sync_enabled_modules(conn)
    assert not any("present = 1" in sql or "WHERE tool_name IN" in sql for sql, _ in conn.queries)
    [catalog_read] = [sql for sql, _ in conn.queries if sql.startswith("SELECT") and "FROM tool_catalog" in sql]
    assert "NOT EXISTS (SELECT 1 FROM module_tool" in catalog_read
    [(insert, params)] = [q for q in conn.queries if q[0].startswith("INSERT INTO tool_catalog")]
    assert params[1] == "gw_native" and len(params) == 8  # one row of 7 values, then the source prefix
    assert "NOT EXISTS (SELECT 1 FROM module_tool" in insert  # the insert checks the ownership too


class _CatalogConn(_Conn):
    """A conn that answers the module_tool read and the catalog read with their own rows."""

    def __init__(self, rows, catalog):
        super().__init__(rows)
        self.catalog = catalog

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        self._last = self.catalog if "FROM tool_catalog" in sql else self.rows

    def fetchall(self):
        return list(self._last)


def test_the_catalog_and_the_test_names_see_a_dynamic_tool_and_its_master():
    from unittest.mock import patch

    from agento.framework.test_run import TEST_MODE_ENV, InvalidTestConfig, parse_test_config

    catalog = [{"id": 5, "source": "module:gw", "tool_name": "gw__one", "alias": "gw__one", "toolset": "ts",
                "description": "d", "default_labels": "[]", "contract_hash": "h" * 40, "reviewed_hash": None,
                "revision": 0, "present": 1, "label_key": None, "mode": None}]
    manifests = [_manifest("gw", dynamic=True)]
    conn = _CatalogConn([_MASTER, _row("gw", "gw__one")], catalog)
    from agento.framework.tool_catalog import load_catalog

    with patch("agento.framework.bootstrap.get_manifests", return_value=manifests):
        [tool] = load_catalog(conn)
    assert tool.requires == "gw"
    with patch("agento.framework.module_discovery.scan_all_modules", return_value=manifests), \
         patch("agento.framework.module_status.filter_enabled", side_effect=lambda ms: ms), \
         patch.dict("os.environ", {TEST_MODE_ENV: "1"}):
        assert parse_test_config('{"stub": ["gw__one"], "real": ["gw"]}', conn=_Conn([_MASTER, _row("gw", "gw__one")])) == {
            "stub": ["gw__one"], "real": ["gw"]}
        with pytest.raises(InvalidTestConfig, match="no module declares: gw__one"):
            parse_test_config('{"stub": ["gw__one"]}', conn=_Conn([]))


def _module(tmp_path, **extra):
    d = tmp_path / "gw"
    d.mkdir()
    (d / "module.json").write_text(json.dumps({"name": "gw", "version": "1.0.0", "description": "d", **extra}))
    return d


def test_the_loader_reads_dynamic_tools(tmp_path):
    assert parse_module_dir(_module(tmp_path, dynamic_tools=True)).dynamic_tools is True


def test_dynamic_tools_defaults_to_false(tmp_path):
    assert parse_module_dir(_module(tmp_path)).dynamic_tools is False


def test_the_validator_refuses_a_manifest_tool_name_with_a_double_underscore(tmp_path):
    tool = {"type": "mcp", "name": "a__b", "description": "d", "toolset": "gw"}
    assert any("'__'" in e for e in validate_module(_module(tmp_path, tools=[tool])))


def test_the_validator_refuses_a_non_boolean_dynamic_tools(tmp_path):
    assert any("dynamic_tools" in e for e in validate_module(_module(tmp_path, dynamic_tools="yes")))


def test_effective_tools_for_view_sees_a_row_added_after_bootstrap():
    """The claim path reads the row fresh and applies its `requires` chain."""
    from unittest.mock import patch

    class _Svc:
        def __init__(self, *a, **k):
            pass

        def get(self, path):
            return {"tools/gw/is_enabled": "1", "tools/gw__one/is_enabled": "1"}.get(path)

    from agento.framework.tool_enablement import effective_tools_for_view

    manifests = [_manifest("gw", dynamic=True)]
    with patch("agento.framework.bootstrap.get_manifests", return_value=manifests), \
         patch("agento.framework.config_resolver.ScopedConfigService", _Svc):
        assert effective_tools_for_view(_Conn([_MASTER, _row("gw", "gw__one")]), 7, ["gw__one", "gw__two"]) == {"gw__one"}


def test_a_claim_reads_the_declarations_once_per_claim_at_100_workers():
    """SCL-1: the snapshot ids and the assessment share one `module_tool` read, within the policy bounds."""
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from unittest.mock import patch

    from agento.framework import tool_risk
    from agento.framework.consumer import Consumer
    from agento.framework.test_run import LabelSnapshot
    from tests.integration.conftest import CONCURRENT_WORKERS_STRESS_TEST

    dynamic_tools = 500
    rows = [_MASTER, *(_row("gw", f"gw__t{i}") for i in range(dynamic_tools))]
    manifests = [_manifest("gw", [{"name": "n"}], dynamic=True)]
    conns = [_Conn(rows) for _ in range(CONCURRENT_WORKERS_STRESS_TEST)]
    seen_ids: list[int] = []

    class _Svc:
        def __init__(self, *a, **k):
            pass

        def get(self, path):
            return "1"

    def snapshot(_conn, ids):
        seen_ids.append(len(ids))
        return LabelSnapshot(labels=set())

    job = SimpleNamespace(test_config=None, agent_view_id=7)
    with patch("agento.framework.consumer.get_manifests", return_value=manifests), \
         patch("agento.framework.bootstrap.get_manifests", return_value=manifests), \
         patch("agento.framework.consumer.load_label_snapshot", side_effect=snapshot), \
         patch("agento.framework.config_resolver.ScopedConfigService", _Svc), \
         patch.object(tool_risk, "modules_changed_since_bootstrap", return_value=False), \
         ThreadPoolExecutor(CONCURRENT_WORKERS_STRESS_TEST) as pool:
        risks = list(pool.map(lambda conn: Consumer._resolve_tool_policy(conn, job), conns))

    # Per claim: the reservation read and the row read, whatever the number of rows.
    assert [len(c.queries) for c in conns] == [2] * CONCURRENT_WORKERS_STRESS_TEST
    assert all(r["tool_coverage"] != "error" for r in risks)
    assert set(seen_ids) == {dynamic_tools + 2}  # the rows, their master and the native tool


def _shipped_native_manifests():
    from agento.framework.bootstrap import CORE_MODULES_DIR
    from agento.framework.module_discovery import scan_all_modules

    return scan_all_modules(CORE_MODULES_DIR, "/nonexistent")


@pytest.mark.parametrize("extra_rows", [0, 1])
def test_a_snapshot_the_budget_accepts_always_resolves_into_a_test_policy(extra_rows):
    """SCL-1: every declared tool is known and may be stubbed, so the declaration budget is the
    policy's own limit. At the budget the real policy builds; one row past it is refused at the read."""
    from agento.framework.declared_tools import MAX_DECLARED_TOOLS
    from agento.framework.test_run import (
        MAX_STUBBED,
        STUB_IN_TEST,
        LabelSnapshot,
        SnapshotTooLarge,
        manifest_tool_keys,
        resolve_test_policy,
    )

    assert MAX_DECLARED_TOOLS == MAX_STUBBED
    manifests = [*_shipped_native_manifests(), _manifest("gw", dynamic=True)]
    native = len(manifest_tool_keys(manifests))
    labels = json.dumps([STUB_IN_TEST])
    conn = _Conn([_MASTER, *(_row("gw", f"gw__t{i}", default_labels=labels)
                             for i in range(MAX_DECLARED_TOOLS - native - 1 + extra_rows))])
    if extra_rows:
        with pytest.raises(SnapshotTooLarge):
            declared_tools(conn, manifests)
        return
    declared = declared_tools(conn, manifests)
    assert len(manifest_tool_keys(declared)) == MAX_DECLARED_TOOLS
    policy = resolve_test_policy({}, LabelSnapshot(labels={STUB_IN_TEST}), declared, stub_labels=[STUB_IN_TEST])
    assert len(policy["known"]) == MAX_DECLARED_TOOLS


def test_a_tool_the_toolbox_cannot_list_is_known_but_never_available():
    """BUG: the claim assessment uses registration eligibility (catalog approval of the live hash and
    an object `input_schema`), as the toolbox registry does; the test policy still knows the tool."""
    from unittest.mock import patch

    from agento.framework import tool_risk
    from agento.framework.test_run import LabelSnapshot, resolve_test_policy

    class _Svc:
        def __init__(self, *a, **k):
            pass

        def get(self, path):
            return "1"

    risk_keys = ("private-data", "untrusted-content", "external-communication")
    snapshot = LabelSnapshot(labels=set(risk_keys), adds={k: {"gw/gw__one"} for k in risk_keys})
    manifests = [_manifest("gw", dynamic=True)]

    def assess(registrable):
        declared = declared_tools(_Conn([_MASTER, _row("gw", "gw__one", registrable=registrable)]), manifests)
        with patch("agento.framework.config_resolver.ScopedConfigService", _Svc), \
             patch.object(tool_risk, "modules_changed_since_bootstrap", return_value=False):
            return declared, tool_risk.assess_run(object(), 7, None, snapshot, declared)

    from agento.framework.tool_enablement import blocked_by, requires_map

    for pending in (0, None):  # a stale review or a bad input_schema; no catalog row
        declared, risk = assess(pending)
        # CLS-1: the admin Tools screen (blocked_by) and tool:list (is_effective) agree: not available.
        assert blocked_by("gw__one", requires_map(declared), lambda name: True) == "gw__one"
        assert (risk["trifecta"], risk["tool_coverage"]) == (False, "complete")
        assert resolve_test_policy({}, snapshot, declared)["known"] == ["gw/gw", "gw/gw__one"]
    assert assess(1)[1]["trifecta"] is True


@pytest.mark.parametrize(("default", "view", "expected"), [
    ({"gw": "0", "gw__one": "1"}, {"gw": "1"}, set()),
    ({"gw__one": "1"}, {"gw": "1"}, set()),
    ({"gw": "1", "gw__one": "1"}, {"gw": "1"}, {"gw__one"}),
])
def test_a_scoped_value_cannot_turn_on_a_master_switch_that_is_off_globally(default, view, expected):
    """TBX-2 (S24): a connector master switch reads the default scope only."""
    from unittest.mock import patch

    from agento.framework.tool_enablement import effective_tools_for_view

    class _Svc:
        def __init__(self, _conn, scope, *_a, **_k):
            self.values = default if scope == "default" else {**default, **view}

        def get(self, path):
            return self.values.get(path.split("/")[1])

    manifests = [_manifest("gw", dynamic=True)]
    conn = _Conn([_row("gw", "gw", requires=None), _row("gw", "gw__one")])
    with patch("agento.framework.bootstrap.get_manifests", return_value=manifests), \
         patch("agento.framework.config_resolver.ScopedConfigService", _Svc):
        assert effective_tools_for_view(conn, 7, ["gw__one"]) == expected


@pytest.mark.parametrize(("master_rows", "blocker"), [
    ([], "gw__one"),                                                  # absent: the row is no declaration
    ([_row("gw", "gw", requires=None, default_labels="null")], "gw__one"),  # the master row is skipped
    ([_row("gw", "gw", requires=None, contract_hash="")], "gw__one"),
])
def test_a_leftover_key_of_an_undeclared_master_does_not_open_its_children(master_rows, blocker):
    """BUG, PLN-3: every link of the chain must be declared, as the toolbox gate requires. A child of a
    master that is absent or fails its own row checks is no declaration (no `--test` name) either."""
    from agento.framework.declared_tools import DynamicTool
    from agento.framework.tool_enablement import blocked_by, is_effective, requires_map

    out = declared_tools(_Conn([*master_rows, _row("gw", "gw__one")]), [_manifest("gw", dynamic=True)])
    assert not any(isinstance(t, DynamicTool) for m in out for t in m.tools)
    requires = requires_map(out)
    assert is_effective("gw__one", requires, lambda name: True) is False
    assert blocked_by("gw__one", requires, lambda name: True) == blocker
    assert is_effective("nobody_declares_it", requires, lambda name: True) is False


def test_the_test_names_take_rows_of_enabled_modules_only():
    """BUG: a disabled module's row is no `--test` name; its manifest tool still is."""
    from unittest.mock import patch

    from agento.framework.tool_enablement import declared_tool_names

    off = _manifest("gw", [{"name": "gw_native"}], dynamic=True)
    with patch("agento.framework.module_discovery.scan_all_modules", return_value=[off]), \
         patch("agento.framework.module_status.filter_enabled",
               side_effect=lambda ms: [m for m in ms if m is not off]):
        names = declared_tool_names(_Conn([_row("gw", "gw__one")]))
    assert names == {"gw_native"}


def test_a_read_past_the_bound_fails_the_snapshot():
    """SCL-1: the read is bounded before the rows are held, and overflow is not a partial list."""
    from agento.framework.declared_tools import MAX_DECLARED_TOOLS
    from agento.framework.test_run import SnapshotTooLarge

    conn = _Conn([_row("gw", f"gw__t{i}") for i in range(MAX_DECLARED_TOOLS)])
    with pytest.raises(SnapshotTooLarge):
        declared_tools(conn, [_manifest("gw", [{"name": "gw"}], dynamic=True)])
    [(sql, params)] = [q for q in conn.queries if "present = 1" in q[0]]
    assert sql.endswith("LIMIT %s") and params[-1] == MAX_DECLARED_TOOLS  # the budget minus 1 native, + 1


def test_the_native_label_defaults_are_built_once_per_bootstrap_with_dynamic_rows():
    """SCL-1: each claim merges rows into new manifest objects; the native defaults stay cached."""
    from unittest.mock import patch

    from agento.framework.test_run import default_labels_by_tool

    manifests = [_manifest("gw", dynamic=True), _manifest("other", [{"name": "o"}])]
    conn = _Conn([_MASTER, _row("gw", "gw__one")])
    with patch("agento.framework.bootstrap.bootstrapped_at", return_value=1), \
         patch("agento.framework.test_run.read_config_defaults", return_value={}) as read:
        first = default_labels_by_tool(declared_tools(conn, manifests))
        second = default_labels_by_tool(declared_tools(conn, manifests))
    assert read.call_count == len(manifests)
    assert first == second
    assert set(first) == {"gw/gw", "other/o", "gw/gw__one"}


@pytest.mark.parametrize("extra", [
    {"requires": None}, {"requires": ""}, {"contract_hash": ""}, {"contract_hash": "z" * 40},
])
def test_a_malformed_callable_row_is_never_available(extra):
    """SEC-9: a callable row with no master does not end the chain at itself, and an empty or
    malformed hash is no approval. The toolbox's `DynamicToolRow` applies the same rule. The valid
    master `gw` is read, so each case fails on its own field only (the control row is available)."""
    from agento.framework.tool_enablement import is_effective, requires_map

    rows = [_MASTER, _row("gw", "gw__ok"), _row("gw", "gw__one", **extra)]
    requires = requires_map(declared_tools(_Conn(rows), [_manifest("gw", dynamic=True)]))
    assert is_effective("gw__ok", requires, lambda name: True) is True
    assert is_effective("gw__one", requires, lambda name: True) is False


@pytest.mark.parametrize(("master", "name", "requires"), [
    ("", "__one", ""),             # an empty master and an empty prefix
    ("", "__one", None),
    ("g", "g__one", "g"),          # an identifier is 2 to 16 chars: [a-z][a-z0-9_]{1,15}
    ("a" * 17, "a" * 17 + "__one", "a" * 17),
    ("Gw", "Gw__one", "Gw"),       # upper case
    ("1gw", "1gw__one", "1gw"),    # starts with a digit
    ("gw", "gw__", "gw"),          # no tool part
    ("gw", "gw__One", "gw"),       # the tool part is a normalized name
    ("gw", "gw____one", "gw_"),    # the tool part starts with `_`
    ("gw", "gw__" + "o" * 47, "gw"),  # longer than 50 chars
], ids=["empty", "empty-null", "short", "long", "upper", "digit", "no-tool", "tool-upper", "tool-underscore",
        "too-long"])
def test_a_callable_row_needs_a_complete_name_of_a_valid_connector(master, name, requires):
    """TBX-2, SEC-9: both parts of `<c>__<t>` are checked before a gate is built. An empty or malformed
    master never ends the chain: the row is no declaration, so it is never available."""
    from agento.framework.declared_tools import DynamicTool
    from agento.framework.tool_enablement import is_effective, requires_map

    rows = [_row("gw", master, requires=None), _row("gw", f"{master}_", requires=None),
            _row("gw", name, requires=requires)]
    out = declared_tools(_Conn(rows), [_manifest("gw", dynamic=True)])
    declared = {t["name"] for m in out for t in m.tools if isinstance(t, DynamicTool)}
    assert name not in declared
    assert master == "gw" or master not in declared  # every master here but `gw` is malformed
    assert is_effective(name, requires_map(out), lambda n: True) is False


@pytest.mark.parametrize("native", [None, "gw", "gw_"])
def test_connectors_gw_and_gw_underscore_are_two_connectors(native):
    """PLN-3: `gw_` is a valid identifier (plan §2), so `gw___search` is its tool (§3), not one of `gw`.
    One connector identity serves the master lookup and the native-collision filter."""
    from agento.framework.tool_enablement import is_effective, requires_map

    rows = [_row("gw", "gw", requires=None), _row("gw", "gw__search", requires="gw"),
            _row("gw", "gw_", requires=None), _row("gw", "gw___search", requires="gw_")]
    manifests = [_manifest("gw", dynamic=True), _manifest("core", [{"name": native}] if native else [])]
    requires = requires_map(declared_tools(_Conn(rows), manifests))
    available = {n for n in ("gw__search", "gw___search") if is_effective(n, requires, lambda n: True)}
    assert available == {"gw__search", "gw___search"} - {f"{native}__search"}


@pytest.mark.parametrize(("manifests", "rows"), [
    # a native master of the same module: a scoped `1` would open it
    ([_manifest("gw", [{"name": "gw"}], dynamic=True)], [_row("gw", "gw__one")]),
    # another connector's master in the same module
    ([_manifest("gw", dynamic=True)], [_MASTER, _row("gw", "zz", requires=None), _row("gw", "zz__one")]),
    # the master of the same name in another module
    ([_manifest("gw", dynamic=True), _manifest("other", dynamic=True)], [_MASTER, _row("other", "gw__one")]),
], ids=["native-master", "wrong-connector", "wrong-module"])
def test_a_callable_row_requires_the_dynamic_master_of_its_own_connector(manifests, rows):
    """TBX-2: the only master of `<c>__<t>` is the dynamic row `<c>` of the same module, as the
    toolbox's registry decides it. Any other link is no declaration, so the row is never available."""
    from agento.framework.declared_tools import DynamicTool
    from agento.framework.tool_enablement import is_effective, requires_map

    out = declared_tools(_Conn(rows), manifests)
    callable_ = {t["name"] for m in out for t in m.tools if isinstance(t, DynamicTool) and "__" in t["name"]}
    assert callable_ == set()
    requires = requires_map(out)
    assert not any(is_effective(n, requires, lambda name: True) for n in ("gw__one", "zz__one"))


def test_a_missing_module_tool_table_fails_the_read():
    """SEC-9, as the toolbox's queryModuleTool: Python never reads a missing table as "no reservation".
    Python runs after `setup:upgrade`, so it needs no pre-migration answer; any missing table raises."""
    import pymysql

    class _Missing(_Conn):
        def execute(self, sql, params=()):
            raise pymysql.err.ProgrammingError(1146, "Table 'module_tool' doesn't exist")

    with pytest.raises(pymysql.err.ProgrammingError):
        declared_tools(_Missing([]), [_manifest("gw", [{"name": "gw"}], dynamic=True)])


@pytest.mark.parametrize(("native", "master", "child"), [
    ("GW", "gw", "gw__one"),          # case: one CONFIG__TOOLS__GW__IS_ENABLED
    ("g-w", "g_w", "g_w__one"),       # `-` folds to `_`
    ("ab-_one", "ab", "ab__one"),     # a native name that keys like a callable row
], ids=["case", "dash", "callable"])
def test_a_native_name_with_the_key_of_a_connector_row_reserves_that_connector(native, master, child):
    """TBX-2: names are compared by the key the config resolver reads (ENV folds case and `-`), never
    by spelling. A native tool with a connector's key stays reserved, and that connector is blocked."""
    from agento.framework.declared_tools import DynamicTool, reserved_names

    rows = [_row("gw", master, requires=None), _row("gw", child, requires=master)]
    assert reserved_names(_Conn(rows), {native, "unrelated"}) == {native}
    out = declared_tools(_Conn(rows), [_manifest("core", [{"name": native}]), _manifest("gw", dynamic=True)])
    assert [t["name"] for m in out for t in m.tools if isinstance(t, ReservedTool)] == [native]
    assert child not in {t["name"] for m in out for t in m.tools if isinstance(t, DynamicTool)}
