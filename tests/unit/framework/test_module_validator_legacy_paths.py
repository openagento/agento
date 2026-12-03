"""`legacy_paths` in system.json: the old config paths a field replaces (CODE-5)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agento.framework.module_validator import validate_module


def _module(tmp_path: Path, fields: dict) -> Path:
    mod = tmp_path / "vault"
    mod.mkdir(exist_ok=True)
    (mod / "module.json").write_text(json.dumps({
        "name": "vault", "version": "1.0.0", "description": "d", "tools": [], "log_servers": [],
    }))
    (mod / "config.json").write_text("{}")
    (mod / "system.json").write_text(json.dumps(fields))
    return mod


def test_a_list_of_module_paths_is_accepted(tmp_path: Path):
    mod = _module(tmp_path, {"host": {"type": "string", "legacy_paths": ["old_mod/alerts/smtp_host"]}})
    assert validate_module(mod) == []


@pytest.mark.parametrize("bad", ["old_mod/host", [], [1], ["no_slash"], ["vault/host"], ["a b/c"], {"a": 1}])
def test_a_bad_value_is_reported(tmp_path: Path, bad):
    mod = _module(tmp_path, {"host": {"type": "string", "legacy_paths": bad}})
    assert any("legacy_paths" in e for e in validate_module(mod))
