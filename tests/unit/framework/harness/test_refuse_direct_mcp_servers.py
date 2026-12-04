"""A run whose config is not toolbox-only does not start (SEC-9, plan 9.3)."""
from __future__ import annotations

import pytest

from agento.framework.config_validation import mcp_servers_in, validate_field_value
from agento.framework.harness import DirectMcpServerRefused, refuse_direct_mcp_servers

TOOLBOX = "http://toolbox:3001"


class _Adapter:
    def __init__(self, result):
        self._result = result

    def direct_mcp_servers(self, artifacts_dir, toolbox_target):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _NoCheck:
    """An out-of-tree adapter that omitted the optional member."""


def test_a_toolbox_only_config_passes(tmp_path):
    refuse_direct_mcp_servers(_Adapter([]), "h", tmp_path, TOOLBOX)


def test_a_direct_server_refuses_by_name_only(tmp_path):
    with pytest.raises(DirectMcpServerRefused) as err:
        refuse_direct_mcp_servers(_Adapter(["zeta", "alpha"]), "h", tmp_path, TOOLBOX)
    assert str(err.value) == "direct MCP server refused: alpha, zeta"


@pytest.mark.parametrize("adapter", [_NoCheck(), _Adapter(RuntimeError("boom")), _Adapter("x"), _Adapter([1])],
                         ids=["no-check", "raises", "not-a-list", "bad-item"])
def test_an_unknown_result_refuses(adapter, tmp_path):
    with pytest.raises(DirectMcpServerRefused, match="direct MCP check missing: h"):
        refuse_direct_mcp_servers(adapter, "h", tmp_path, TOOLBOX)


def test_materialize_ends_with_the_check():
    import inspect

    from agento.framework import run_preparation

    source = inspect.getsource(run_preparation.materialize_run_workspace)
    assert source.index("refuse_direct_mcp_servers(") > source.index("write_credentials(")
    assert source.rstrip().endswith("return artifacts_dir, artifacts_dir")


@pytest.mark.parametrize("native,value,found", [
    ("json", '{"mcpServers": {}}', True), ("json", '{"permissions": {}}', False), ("json", "not json", False),
    ("toml", "[mcp_servers.x]\ncommand = 'a'\n", True), ("toml", "model = 'o3'", False), (None, '{"mcpServers": {}}', False),
])
def test_a_passthrough_value_with_mcp_servers_is_found(native, value, found):
    assert mcp_servers_in(native, value) is found


def test_config_set_refuses_mcp_servers_in_a_passthrough():
    field = {"type": "textarea", "native_config": "json"}
    assert "connector" in validate_field_value(field, '{"mcpServers": {"a": {}}}')
    assert validate_field_value(field, '{"permissions": {"deny": ["WebFetch"]}}') is None


def test_the_shipped_passthroughs_declare_their_format():
    import json
    from pathlib import Path

    import agento

    root = Path(agento.__file__).parent / "modules"
    for module, field, fmt in (("claude", "settings", "json"), ("codex", "config", "toml"), ("pi", "settings", "json")):
        assert json.loads((root / module / "system.json").read_text())[field]["native_config"] == fmt


def test_the_old_direct_server_field_is_gone():
    import json
    from pathlib import Path

    import agento

    schema = json.loads((Path(agento.__file__).parent / "modules/agent_view/system.json").read_text())
    assert "mcp/servers" not in schema


def test_a_native_config_value_with_mcp_servers_fails_the_manifest_and_the_registry(tmp_path):
    from agento.framework.module_validator import _validate_module
    from tests.module_writer import write_module

    for native, default, bad in (("json", '{"mcpServers": {}}', True), ("yaml", "", True), ("json", "{}", False)):
        mod = write_module(tmp_path / f"m{native}{bad}{len(default)}", "demo", system_json={
            "x/settings": {"type": "textarea", "label": "S", "native_config": native, "default": default}})
        result = _validate_module(mod)
        errors = result[0] if isinstance(result, tuple) else result
        assert any("native_config" in e or "MCP servers" in e for e in errors) is bad, (native, errors)
