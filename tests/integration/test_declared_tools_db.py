"""``declared_tools`` and the Python catalog sync against a real database (D-MCP-GW-1)."""
from __future__ import annotations

from pathlib import Path

import pytest

from agento.framework import declared_tools as dt_mod
from agento.framework.declared_tools import DynamicTool, ReservedTool, declared_tools
from agento.framework.module_loader import ModuleManifest
from agento.framework.tool_catalog import CatalogEntry, _labels_of, sync_catalog

from .conftest import _test_connection

# The gate tests write `mcp_connector`, which the gateway test files also clear.
pytestmark = pytest.mark.xdist_group("mcp_gateway_sync")

_STATE = "SELECT id, present, revision, contract_hash FROM tool_catalog WHERE source NOT LIKE 'module:dt\\_%%' ORDER BY id"


@pytest.fixture
def conn():
    c = _test_connection(autocommit=True)
    yield c
    with c.cursor() as cur:
        cur.execute("DELETE FROM mcp_connector WHERE identifier LIKE 'dtg%%'")
        cur.execute("DELETE FROM module_tool WHERE module LIKE 'dt\\_%%'")
        cur.execute("DELETE FROM tool_catalog WHERE source LIKE 'module:dt\\_%%' OR source = 'module:dtnative'")
    c.close()


def _manifest(name, tools=(), dynamic=False):
    return ModuleManifest(name=name, version="1", description="d", path=Path("/x"),
                          tools=list(tools), dynamic_tools=dynamic)


def _declare(cur, name, *, module="dt_gw", schema='{"type": "object"}', present=1, catalog=("a", "a")):
    cur.execute(
        "INSERT INTO module_tool (module, tool_name, toolset, description, input_schema, requires, "
        "default_labels, present, contract_hash) VALUES (%s, %s, 'ts', 'd', %s, %s, '[]', %s, %s)",
        (module, name, schema, name.partition("__")[0] if "__" in name else None, present, "a" * 40),
    )
    if catalog is not None:
        contract, reviewed = catalog
        cur.execute(
            "INSERT INTO tool_catalog (source, tool_name, alias, default_labels, contract_hash, reviewed_hash) "
            "VALUES (%s, %s, %s, '[]', %s, %s)",
            (f"module:{module}", name, name, contract * 40, reviewed and reviewed * 40),
        )


def _unrelated_entries(cur) -> list[CatalogEntry]:
    """The present ``module:*`` rows this file does not own, as entries: a sync with them changes no
    row that another test of the session database relies on (TST-1)."""
    cur.execute("SELECT source, tool_name, alias, toolset, description, default_labels, contract_hash "
                "FROM tool_catalog WHERE present = 1 AND source LIKE 'module:%%' AND source NOT LIKE 'module:dt\\_%%'")
    return [CatalogEntry(r["source"], r["tool_name"], r["alias"], r["toolset"], r["description"],
                         _labels_of(r["default_labels"]), r["contract_hash"]) for r in cur.fetchall()]


def test_registrable_is_the_toolbox_rule(conn):
    """BUG: approved live hash and an object input_schema, as the toolbox's registry decides it."""
    with conn.cursor() as cur:
        _declare(cur, "dtc")  # the connector's master switch
        _declare(cur, "dtc__ok")
        _declare(cur, "dtc__pending", catalog=("a", None))
        _declare(cur, "dtc__stale", catalog=("b", "b"))
        _declare(cur, "dtc__nocatalog", catalog=None)
        _declare(cur, "dtc__array", schema="[1]")
    [m] = declared_tools(conn, [_manifest("dt_gw", dynamic=True)])
    assert {t["name"]: t["registrable"] for t in m.tools if isinstance(t, DynamicTool)} == {"dtc": True,
        "dtc__ok": True, "dtc__pending": False, "dtc__stale": False, "dtc__nocatalog": False, "dtc__array": False}


@pytest.mark.parametrize("variant", ["A", "á", "Á"])
def test_only_a_byte_equal_catalog_hash_approves_a_row(conn, variant):
    """SEC-9: the approval compares the hashes byte by byte, never by the column collation, under
    which a case or accent variant of the live hex hash would compare equal."""
    with conn.cursor() as cur:
        _declare(cur, "dtc")
        _declare(cur, "dtc__variant", catalog=(variant, variant))
        _declare(cur, "dtc__half", catalog=("a", variant))
        cur.execute("SELECT %s = %s AS eq", ("a" * 40, variant * 40))
        assert cur.fetchone()["eq"] == 1  # the collation of this database cannot tell them apart
    [m] = declared_tools(conn, [_manifest("dt_gw", dynamic=True)])
    assert {t["name"]: t["registrable"] for t in m.tools if isinstance(t, DynamicTool)} == {
        "dtc": True, "dtc__variant": False, "dtc__half": False}


def test_a_connector_keeps_its_name_while_its_module_is_off_and_its_row_absent(conn):
    """TBX-2: the reservation ignores module enablement and `present`; deleting the rows releases it."""
    with conn.cursor() as cur:
        _declare(cur, "dtgw", present=0)
    manifests = [_manifest("dt_core", [{"name": "dtgw"}])]
    [m] = declared_tools(conn, manifests)
    assert isinstance(m.tools[0], ReservedTool)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM module_tool WHERE tool_name = 'dtgw'")
    assert declared_tools(conn, manifests)[0] is manifests[0]


@pytest.mark.parametrize(("stored", "native"), [("DTGW", "DTGW"), ("DTGW", "dtgw"), ("dt-gw", "dt_gw")])
def test_a_stored_name_reserves_every_native_name_of_its_key(conn, stored, native):
    """TBX-2: `tool_name` is `ascii_bin`, so the lookup folds the stored spelling; a stored `DTGW`
    still reserves the native `DTGW` and `dtgw` (one ENV switch)."""
    with conn.cursor() as cur:
        _declare(cur, stored, catalog=None)
    [m] = declared_tools(conn, [_manifest("dt_core", [{"name": native}])])
    assert isinstance(m.tools[0], ReservedTool)


def test_a_padded_stored_name_does_not_hide_the_reservation_of_its_exact_twin(conn):
    """TBX-2: the `tool_key` column pads, so `gw ` matches `gw`. Both rows come back from the read and
    the byte-exact compare finds the exact twin: the native `dtgw` stays reserved."""
    with conn.cursor() as cur:
        _declare(cur, "DTGW ", catalog=None)
        _declare(cur, "dtgw", catalog=None)
    [m] = declared_tools(conn, [_manifest("dt_core", [{"name": "dtgw"}])])
    assert isinstance(m.tools[0], ReservedTool)


def test_a_reservation_read_over_its_bound_fails_closed(conn, monkeypatch):
    """SEC-9: a cut read could omit a reservation, so more matching names than the bound is an error."""
    from agento.framework.test_run import SnapshotTooLarge

    monkeypatch.setattr(dt_mod, "_RESERVED_LIMIT", 2)
    with conn.cursor() as cur:
        for name in ("DTGW", "dtgw", "DtGw"):
            _declare(cur, name, catalog=None)
    with pytest.raises(SnapshotTooLarge):
        declared_tools(conn, [_manifest("dt_core", [{"name": "dtgw"}])])


@pytest.mark.parametrize(("schema", "catalog", "child_declared"), [
    ("[1]", ("a", "a"), False),                 # an approved master whose input_schema is no object
    ('{"type": "object"}', ("a", None), True),  # a valid master that waits for its review
], ids=["array-master", "pending-master"])
def test_a_master_counts_by_its_schema_shape_not_by_its_review(conn, schema, catalog, child_declared):
    """PLN-3: the master set needs an object input_schema on the master's own row."""
    with conn.cursor() as cur:
        _declare(cur, "dtc", schema=schema, catalog=catalog)
        _declare(cur, "dtc__one")
    [m] = declared_tools(conn, [_manifest("dt_gw", dynamic=True)])
    assert ("dtc__one" in {t["name"] for t in m.tools if isinstance(t, DynamicTool)}) is child_declared


def test_the_python_sync_never_writes_a_discovered_catalog_row(conn):
    """PLN-3 (plan §4): discovery owns the contract and presence of a dynamic tool's catalog row.
    TST-1: the sync leaves every row of the session database that this file does not own as it was."""
    with conn.cursor() as cur:
        _declare(cur, "dtc__one", catalog=("b", "b"))
        # A native row outside this file's `dt_` rows, as the session's other tests write them.
        cur.execute("INSERT INTO tool_catalog (source, tool_name, alias, default_labels, contract_hash) "
                    "VALUES ('module:dtnative', 'dtn_tool', 'dtn_tool', '[]', %s)", ("a" * 40,))
        entries = _unrelated_entries(cur)
        cur.execute(_STATE)
        before = cur.fetchall()
    sync_catalog(conn, entries)  # a Python sync whose snapshot has no dynamic tool at all
    with conn.cursor() as cur:
        cur.execute("SELECT contract_hash, reviewed_hash, present, revision FROM tool_catalog "
                    "WHERE source = 'module:dt_gw' AND tool_name = 'dtc__one'")
        assert cur.fetchone() == {"contract_hash": "b" * 40, "reviewed_hash": "b" * 40, "present": 1, "revision": 0}
        cur.execute(_STATE)
        assert cur.fetchall() == before


class _RaceCursor:
    """A cursor that runs ``hook`` once, right after the sync's read and before its writes."""

    def __init__(self, cur, hook):
        self._cur, self._hook = cur, hook

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._cur.close()

    def fetchall(self):
        rows = self._cur.fetchall()
        self._hook()
        return rows


class _RaceConn:
    def __init__(self, conn, hook):
        self._conn, self._hook = conn, hook

    def cursor(self):
        return _RaceCursor(self._conn.cursor(), self._hook)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()


@pytest.mark.parametrize("wanted", ["update", "mark-absent", "insert"])
def test_the_python_sync_never_writes_a_row_that_discovery_took_after_the_read(conn, wanted):
    """PLN-3: discovery commits its declaration of a former manifest tool between the sync's read
    and its write. The write itself checks the ownership, so the sync changes nothing."""
    with conn.cursor() as cur:
        if wanted != "insert":
            cur.execute("INSERT INTO tool_catalog (source, tool_name, alias, default_labels, contract_hash) "
                        "VALUES ('module:dt_gw', 'dtgw', 'dtgw', '[]', %s)", ("a" * 40,))
        entries = _unrelated_entries(cur)
    if wanted != "mark-absent":  # the manifest still declares it: the sync queues an UPDATE or INSERT
        entries.append(CatalogEntry("module:dt_gw", "dtgw", "dtgw", None, None, frozenset(), "c" * 40))
    if wanted == "insert":  # TST-1: the same INSERT statement also carries a row nobody else owns
        entries.append(CatalogEntry("module:dt_gw", "dtother", "dtother", None, None, frozenset(), "c" * 40))

    def discover():
        with conn.cursor() as cur:
            _declare(cur, "dtgw", catalog=None)

    sync_conn = _test_connection(autocommit=False)
    try:
        result = sync_catalog(_RaceConn(sync_conn, discover), entries)
    finally:
        sync_conn.close()
    # BUG: the counts are the rows the guarded writes changed, not the work queued before the race.
    assert (result.changed, result.absent, result.inserted) == (0, 0, int(wanted == "insert"))
    with conn.cursor() as cur:
        cur.execute("SELECT tool_name, contract_hash, present, revision FROM tool_catalog "
                    "WHERE source = 'module:dt_gw' ORDER BY tool_name")
        assert cur.fetchall() == (
            [{"tool_name": "dtother", "contract_hash": "c" * 40, "present": 1, "revision": 0}] if wanted == "insert"
            else [{"tool_name": "dtgw", "contract_hash": "a" * 40, "present": 1, "revision": 0}])


def test_the_python_sync_inserts_no_row_for_a_discovered_declaration(conn):
    """PLN-3: the insert checks the ownership too. A stale manifest entry for a tool that a
    `module_tool` row declares, with no catalog row yet, gets no catalog row from the sync."""
    with conn.cursor() as cur:
        _declare(cur, "dtgw", catalog=None)
        entries = _unrelated_entries(cur)
    entries.append(CatalogEntry("module:dt_gw", "dtgw", "dtgw", None, None, frozenset(), "c" * 40))
    assert sync_catalog(conn, entries).inserted == 0
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM tool_catalog WHERE source = 'module:dt_gw' AND tool_name = 'dtgw'")
        assert cur.fetchone() == {"n": 0}


def test_the_python_sync_inserts_new_rows_in_batches(conn, monkeypatch):
    """CODE-8, SCL-1: a new catalog gets one INSERT per chunk of rows, not one per row, as the driver
    sends them (the guarded INSERT ... SELECT is no form that PyMySQL's executemany batches)."""
    import pymysql.cursors

    from agento.framework import tool_catalog

    sent = []
    real_query = pymysql.cursors.Cursor._query

    def counting(self, q):
        sent.append(q)
        return real_query(self, q)

    with conn.cursor() as cur:
        entries = _unrelated_entries(cur)
    entries += [CatalogEntry("module:dt_new", f"dtn{i}", f"dtn{i}", None, None, frozenset(), "c" * 40)
                for i in range(5)]
    monkeypatch.setattr(tool_catalog, "_INSERT_CHUNK", 2)
    monkeypatch.setattr(pymysql.cursors.Cursor, "_query", counting)
    assert sync_catalog(conn, entries).inserted == 5
    assert len([q for q in sent if q.startswith("INSERT INTO tool_catalog")]) == 3
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM tool_catalog WHERE source = 'module:dt_new' AND present = 1")
        assert cur.fetchone() == {"n": 5}


# ---- the module gate: the Python twin of the toolbox `dynamicToolGate` (SEC-9) ----------------------------------


def _gated_manifest(cls="src.gate.ConnectorGate"):
    import agento

    path = Path(agento.__file__).parent / "modules" / "mcp_gateway"
    return ModuleManifest(name="dt_gw", version="1", description="d", path=path, dynamic_tools=True,
                          provides={"dynamic_tool_gates": [{"class": cls}]})


def _connector(cur, identifier, *, synced):
    cur.execute("INSERT INTO mcp_connector (identifier, name, url, auth_type, public_headers, secret_header_names,"
                " config_revision, synced_revision) VALUES (%s, 'n', 'https://x.example/', 'none', '{}', '[]', 2, %s)", (identifier, 2 if synced else 1))


def _registrable(conn, manifest):
    [m] = declared_tools(conn, [manifest])
    return {t["name"]: t["registrable"] for t in m.tools if isinstance(t, DynamicTool)}


def test_a_tool_of_an_unsynced_connector_is_not_registrable(conn):
    with conn.cursor() as cur:
        _connector(cur, "dtgone", synced=False)
        _declare(cur, "dtgone")
        _declare(cur, "dtgone__a")
    assert _registrable(conn, _gated_manifest()) == {"dtgone": False, "dtgone__a": False}


def test_a_synced_tool_needs_its_connector_tool_row(conn):
    with conn.cursor() as cur:
        _connector(cur, "dtgtwo", synced=True)
        _declare(cur, "dtgtwo")
        _declare(cur, "dtgtwo__bound")
        _declare(cur, "dtgtwo__loose")
        cur.execute("SELECT id FROM mcp_connector WHERE identifier = 'dtgtwo'")
        cid = cur.fetchone()["id"]
        cur.execute("SELECT id FROM module_tool WHERE tool_name = 'dtgtwo__bound'")
        mid = cur.fetchone()["id"]
        cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at,"
                    " last_seen_at) VALUES (%s, %s, 'bound', NOW(), NOW())", (cid, mid))
    assert _registrable(conn, _gated_manifest()) == {"dtgtwo": True, "dtgtwo__bound": True, "dtgtwo__loose": False}


def test_a_gate_that_cannot_load_accepts_nothing(conn):
    with conn.cursor() as cur:
        _connector(cur, "dtgthr", synced=True)
        _declare(cur, "dtgthr")
    assert _registrable(conn, _gated_manifest("src.nowhere.Nothing")) == {"dtgthr": False}


def test_a_module_with_no_gate_keeps_the_toolbox_approval_rule(conn):
    with conn.cursor() as cur:
        _declare(cur, "dtgfour")
    assert _registrable(conn, _manifest("dt_gw", dynamic=True)) == {"dtgfour": True}


def test_a_tool_bound_to_another_connector_than_its_requires_is_not_registrable(conn):
    """Batch and per-call gate apply one rule: the binding is the connector `requires` names."""
    with conn.cursor() as cur:
        _connector(cur, "dtgfive", synced=True)
        _connector(cur, "dtgsix", synced=True)
        _declare(cur, "dtgfive")
        _declare(cur, "dtgfive__x")
        cur.execute("SELECT id FROM mcp_connector WHERE identifier = 'dtgsix'")
        other = cur.fetchone()["id"]
        cur.execute("SELECT id FROM module_tool WHERE tool_name = 'dtgfive__x'")
        mid = cur.fetchone()["id"]
        cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at,"
                    " last_seen_at) VALUES (%s, %s, 'x', NOW(), NOW())", (other, mid))
    assert _registrable(conn, _gated_manifest()) == {"dtgfive": True, "dtgfive__x": False}


def test_every_tool_name_check_knows_a_connector_tool(conn):
    """CLASS guard: tool:enable/disable, role grants and config writes ask one function, which counts a
    connector tool (`module_tool` row of the enabled gateway module). An unknown name is still refused."""
    from agento.framework.access import accounts
    from agento.framework.config_write import validate_web_path
    from agento.framework.tool_enablement import require_declared_tool

    try:
        with conn.cursor() as cur:
            _declare(cur, "dtg", module="mcp_gateway")
            _declare(cur, "dtg__echo", module="mcp_gateway")
        require_declared_tool("dtg__echo", conn)
        accounts._check_grant(conn, "tool", "dtg__echo", None, 1)
        assert validate_web_path(conn, "tools/dtg__echo/is_enabled") is True
        with pytest.raises(SystemExit, match="Unknown tool"):
            require_declared_tool("dtg__nope", conn)
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM module_tool WHERE tool_name LIKE 'dtg%%'")
            cur.execute("DELETE FROM tool_catalog WHERE tool_name LIKE 'dtg%%'")


def test_the_review_state_is_the_live_contract_against_the_catalog_approval(conn):
    with conn.cursor() as cur:
        _declare(cur, "dtg__approved", catalog=("a", "a"))      # approved: a pending sync may block it, review is not needed
        _declare(cur, "dtg__changed", catalog=("a", "b"))       # the contract changed after the approval
        _declare(cur, "dtg__new", catalog=("a", None))          # never approved
        _declare(cur, "dtg__stale", catalog=("b", "a"))         # reviewed hash equals the live one, the catalog contract does not
        _declare(cur, "dtg__nocat", catalog=None)               # no catalog row yet
        _declare(cur, "dtg__gone", present=0, catalog=("a", None))
        got = dt_mod.unreviewed_tools(conn)
    src = "module:dt_gw"
    assert {(src, n) for n in ("dtg__changed", "dtg__new", "dtg__stale", "dtg__nocat")} <= got
    assert not {(src, "dtg__approved"), (src, "dtg__gone")} & got
    assert ("module:other", "dtg__changed") not in got   # the key is (source, name): a native tool of that name is not marked


def test_the_connector_review_count_uses_the_same_predicate(conn):
    from agento.modules.mcp_gateway.src import service

    with conn.cursor() as cur:
        cur.execute("INSERT INTO mcp_connector (identifier, name, url, auth_type, status, public_headers, secret_header_names) VALUES ('dtgrc', 'x', 'https://a.example/', 'none', 'connected', '{}', '[]')")
        cid = cur.lastrowid
        for n, cat in (("dtg__ok", ("a", "a")), ("dtg__stale", ("b", "a"))):
            _declare(cur, n, catalog=cat)
            cur.execute("INSERT INTO mcp_connector_tool (connector_id, module_tool_id, remote_name, first_seen_at, last_seen_at)"
                        " SELECT %s, id, tool_name, NOW(), NOW() FROM module_tool WHERE tool_name = %s", (cid, n))
    got = service.get_connector(conn, cid)
    assert (got["tool_count"], got["review_count"]) == (2, 1)
