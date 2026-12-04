"""Tests for the Skills/Tools admin data layer: enablement resolution + toolset grouping."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from agento.framework.admin.app import AdminApp
from agento.framework.admin.data import (
    EnablementItem,
    _scan_tools_by_toolset,
    get_all_skill_names,
    get_skill_states,
    get_tool_states,
)
from agento.framework.admin.screens._enablement import prompt_label
from agento.framework.admin.screens.skills import SkillsScreen
from agento.framework.admin.screens.tools import ToolsScreen
from agento.framework.tool_enablement import RequiresMap


def _real_core_manifests():
    """Real scanned+enabled core manifests — needed wherever a test exercises the
    module-agnostic config.json fallback, since conftest does not bootstrap()."""
    from agento.framework.bootstrap import CORE_MODULES_DIR
    from agento.framework.module_loader import scan_modules
    from agento.framework.module_status import filter_enabled

    return filter_enabled(scan_modules(CORE_MODULES_DIR))


def _mock_conn(rows=None, raises=False):
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    if raises:
        cursor.execute.side_effect = Exception("no such table: skill_registry")
    elif rows is not None:
        cursor.fetchall.return_value = rows
    return conn, cursor


def _manifest(name, tools):
    m = MagicMock()
    m.name = name
    m.tools = tools
    return m


class TestGetAllSkillNames:
    def test_returns_sorted_names(self):
        conn, _ = _mock_conn(rows=[{"name": "alpha"}, {"name": "beta"}])
        assert get_all_skill_names(conn) == ["alpha", "beta"]

    def test_empty_when_no_conn(self):
        assert get_all_skill_names(None) == []

    def test_graceful_empty_when_table_absent(self):
        conn, _ = _mock_conn(raises=True)
        assert get_all_skill_names(conn) == []


class TestScanToolsByToolset:
    def test_groups_by_toolset_with_fallback_and_cross_module(self):
        manifests = [
            _manifest("bi", [
                {"name": "mssql_bi_stock", "toolset": "BI Warehouse"},
                {"name": "mssql_bi_sales", "toolset": "BI Warehouse"},
            ]),
            _manifest("erp", [
                {"name": "mssql_nav_erp", "toolset": "BI Warehouse"},  # cross-module, same toolset
                {"name": "mysql_wms"},  # no toolset -> falls back to module name "erp"
            ]),
        ]
        # Patched at `scan_all_modules`, the ONE discovery path: a per-root scan here
        # would pass while the screen read a different module set than the toolbox gate.
        with patch("agento.framework.module_discovery.scan_all_modules",
                   return_value=manifests), patch(
            "agento.framework.module_status.filter_enabled", side_effect=lambda x: x
        ):
            groups = _scan_tools_by_toolset()

        d = dict(groups)
        # toolsets sorted; "BI Warehouse" (capital B) sorts before "erp"
        assert [ts for ts, _ in groups] == ["BI Warehouse", "erp"]
        # cross-module tools merged under the shared toolset, names sorted, each with its own source
        assert d["BI Warehouse"] == [("mssql_bi_sales", "module:bi"), ("mssql_bi_stock", "module:bi"),
                                     ("mssql_nav_erp", "module:erp")]
        # fallback to module name when toolset omitted
        assert d["erp"] == [("mysql_wms", "module:erp")]


class TestGetToolStates:
    def test_resolution_and_explicit_here(self):
        merged = {
            "tools/jira_search/is_enabled": ("1", False),
            "tools/jira_create/is_enabled": ("0", False),
        }
        subset = {"tools/jira_search/is_enabled": ("1", False)}  # set at this scope
        conn, _ = _mock_conn()
        with patch(
            "agento.framework.admin.data._scan_tools_by_toolset",
            return_value=[("Jira", [("jira_create", "module:jira"), ("jira_search", "module:jira")])],
        ), patch(
            "agento.framework.scoped_config.build_scoped_overrides", return_value=merged
        ), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value=subset
        ):
            groups = get_tool_states(conn, scope="workspace", scope_id=3)

        assert len(groups) == 1
        toolset, items = groups[0]
        assert toolset == "Jira"
        by = {i.name: i for i in items}
        assert by["jira_search"].enabled is True
        assert by["jira_search"].explicit_here is True
        assert by["jira_create"].enabled is False
        assert by["jira_create"].explicit_here is False

    def test_requires_always_and_catalog_only_when_asked(self):
        from agento.framework.tool_catalog import CatalogTool

        row = CatalogTool(id=4, source="module:jira", tool_name="jira_search", alias="jira_search", toolset="Jira",
                          description=None, requires=None, labels=frozenset({"untrusted-content", "private-data"}),
                          reviewed=True, contract_hash="c", revision=3, present=True)
        load = MagicMock(return_value=[row])
        conn, _ = _mock_conn()
        with patch(
            "agento.framework.admin.data._scan_tools_by_toolset",
            return_value=[("Jira", [("jira_search", "module:jira"), ("jira_create", "module:jira")])],
        ), patch(
            "agento.framework.tool_enablement.scan_tool_requires",
            return_value=RequiresMap({"jira_create": "jira_search", "jira_search": None}),
        ), patch(
            "agento.framework.scoped_config.build_scoped_overrides", return_value={}
        ), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value={}
        ), patch("agento.framework.tool_catalog.load_catalog", load):
            plain = {i.name: i for i in get_tool_states(conn)[0][1]}
            load.assert_not_called()
            full = {i.name: i for i in get_tool_states(conn, with_catalog=True)[0][1]}

        assert (plain["jira_create"].requires, plain["jira_create"].catalog) == ("jira_search", None)
        assert load.call_args.kwargs == {"manifests": ()}
        assert full["jira_search"].catalog == {"id": 4, "source": "module:jira",
                                               "labels": ["private-data", "untrusted-content"],
                                               "reviewed": True, "revision": 3}
        assert full["jira_create"].catalog is None

    def test_the_catalog_row_is_joined_by_source_and_name(self):
        """BUG: a reserved native tool and a connector master share a name. The connector's later
        catalog row must not supply the native tool's catalog id, labels or review state."""
        from agento.framework.tool_catalog import CatalogTool

        def row(id_, source):
            return CatalogTool(id=id_, source=source, tool_name="gw", alias="gw", toolset=None, description=None,
                               requires=None, labels=frozenset(), reviewed=id_ == 1, contract_hash="c",
                               revision=0, present=True)

        conn, _ = _mock_conn()
        with patch(
            "agento.framework.admin.data._scan_tools_by_toolset", return_value=[("core", [("gw", "module:core")])],
        ), patch(
            "agento.framework.tool_enablement.scan_tool_requires", return_value=RequiresMap({"gw": "gw"}),
        ), patch("agento.framework.scoped_config.build_scoped_overrides", return_value={}), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value={}
        ), patch("agento.framework.tool_catalog.load_catalog", return_value=[row(1, "module:core"), row(2, "module:gw")]):
            [item] = get_tool_states(conn, with_catalog=True)[0][1]
        assert (item.name, item.catalog["id"], item.catalog["source"]) == ("gw", 1, "module:core")

    def test_agent_view_scope_includes_workspace_tier(self):
        conn, cursor = _mock_conn()
        cursor.fetchone.return_value = {"workspace_id": 7}
        captured = {}

        def _fake_build(c, agent_view_id=None, workspace_id=None, *, strict=False):
            captured["agent_view_id"] = agent_view_id
            captured["workspace_id"] = workspace_id
            return {}

        with patch(
            "agento.framework.admin.data._scan_tools_by_toolset",
            return_value=[("core", [("browser", "module:core")])],
        ), patch(
            "agento.framework.scoped_config.build_scoped_overrides", side_effect=_fake_build
        ), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value={}
        ):
            get_tool_states(conn, scope="agent_view", scope_id=5)

        assert captured == {"agent_view_id": 5, "workspace_id": 7}

    def test_missing_row_is_disabled(self):
        # A tool with no config.json default: opt-in means no row -> disabled.
        # (`browser` is NOT such a tool — core/config.json ships it enabled, see below.)
        conn, _ = _mock_conn()
        with patch(
            "agento.framework.admin.data._scan_tools_by_toolset",
            return_value=[("demo", [("demo_no_default", "module:demo")])],
        ), patch(
            "agento.framework.scoped_config.build_scoped_overrides", return_value={}
        ), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value={}
        ):
            groups = get_tool_states(conn, scope="default", scope_id=0)
        item = groups[0][1][0]
        assert item.name == "demo_no_default"
        assert item.enabled is False  # opt-in: no row -> disabled
        assert item.explicit_here is False

    def test_first_class_config_json_default_resolves_enabled(self):
        """A module may ship a tool enabled by default; Python must see that.

        `core/config.json` enables `browser`. Before the literal-path fallback in
        ScopedConfigService, Python could not resolve module-agnostic
        `tools/<name>/is_enabled` keys and reported such a tool as disabled while the
        toolbox gate ran it — the screen contradicting the runtime.
        """
        conn, _ = _mock_conn()
        with patch(
            "agento.framework.admin.data._scan_tools_by_toolset",
            return_value=[("browser", [("browser", "module:browser")])],
        ), patch(
            "agento.framework.scoped_config.build_scoped_overrides", return_value={}
        ), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value={}
        ), patch(
            "agento.framework.bootstrap.get_manifests", return_value=_real_core_manifests()
        ):
            groups = get_tool_states(conn, scope="default", scope_id=0)
        item = groups[0][1][0]
        assert item.name == "browser"
        assert item.enabled is True
        assert item.explicit_here is False


class TestGetSkillStates:
    def test_resolution_dash_safe_and_inherited(self):
        merged = {
            "skill/git-workflow/is_enabled": ("1", False),  # dash-named, set here
            "skill/beta/is_enabled": ("1", False),          # enabled via inheritance
            "skill/off/is_enabled": ("0", False),           # explicitly disabled
        }
        subset = {"skill/git-workflow/is_enabled": ("1", False)}
        conn, _ = _mock_conn()
        with patch(
            "agento.framework.admin.data.get_all_skill_names",
            return_value=["beta", "git-workflow", "off"],
        ), patch(
            "agento.framework.scoped_config.build_scoped_overrides", return_value=merged
        ), patch(
            "agento.framework.scoped_config.load_scoped_db_overrides", return_value=subset
        ):
            skills = get_skill_states(conn, scope="workspace", scope_id=3)

        by = {s.name: s for s in skills}
        assert by["git-workflow"].enabled is True  # resolved dash-exact via .overrides
        assert by["git-workflow"].explicit_here is True
        assert by["beta"].enabled is True
        assert by["beta"].explicit_here is False  # inherited
        assert by["off"].enabled is False


class TestPromptLabel:
    def test_inherited_enable_is_annotated(self):
        inherited = EnablementItem(name="jira", path="tools/jira/is_enabled", enabled=True, explicit_here=False)
        local = EnablementItem(name="jira", path="tools/jira/is_enabled", enabled=True, explicit_here=True)
        disabled = EnablementItem(name="jira", path="tools/jira/is_enabled", enabled=False, explicit_here=False)
        assert "(inherited)" in prompt_label(inherited)
        assert prompt_label(local) == "jira"
        assert prompt_label(disabled) == "jira"


class TestScreenRegistration:
    def test_skills_and_tools_registered(self):
        assert AdminApp.SCREENS.get("skills") is SkillsScreen
        assert AdminApp.SCREENS.get("tools") is ToolsScreen
        assert "access" not in AdminApp.SCREENS

    def test_item_dataclass(self):
        item = EnablementItem(name="t", path="tools/t/is_enabled", enabled=True, explicit_here=False)
        assert item.path == "tools/t/is_enabled"
