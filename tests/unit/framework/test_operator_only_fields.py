"""SEC-7: a field that picks where account mail (and the tokens in it) goes is never set or deleted in the panel."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from agento.framework import config_resolver, config_write
from agento.framework.bootstrap import CORE_MODULES_DIR

CORE_SYSTEM = json.loads((Path(CORE_MODULES_DIR) / "core" / "system.json").read_text())
# alerts/smtp_tls is no legacy path of a core field, but turning it off sends the relay password in clear
RELAY_PATHS = sorted({f"core/{f}" for f in ("smtp_host", "smtp_port", "smtp_user", "smtp_from", "smtp_reply_to")}
                     | {"app_monitor/alerts/smtp_tls"}
                     | {p for field in CORE_SYSTEM.values() for p in field.get("legacy_paths", [])
                        if p.rpartition("/")[2] != "smtp_password"})


@pytest.mark.parametrize("path", RELAY_PATHS)
def test_a_relay_field_is_refused_for_the_panel_set_and_delete(path):
    for check in (lambda: config_write.validate_web_path(None, path),
                  lambda: config_write.save_config(None, path, "evil.example.com", scope="default", scope_id=0,
                                                   allow_secret=False)):
        with pytest.raises(config_write.ConfigWriteError) as refused:
            check()
        assert refused.value.code == "CONFIG_USE_CLI"


def test_every_legacy_path_of_a_core_field_is_as_closed_as_the_core_field():
    """A new legacy path of a relay field cannot be forgotten: the delete would fall back to it."""
    for name, field in CORE_SYSTEM.items():
        if name.startswith("smtp_") and field.get("type") != "obscure":
            assert field.get("access") == "operator_only", name
            for path in field.get("legacy_paths", []):
                with pytest.raises(config_write.ConfigWriteError):
                    config_write.validate_web_path(None, path)


def test_an_ordinary_field_is_still_open_to_the_panel():
    assert config_write.validate_web_path(None, "core/timezone") is False


class _Boom(Exception):
    pass


def test_a_decrypt_error_text_and_traceback_stay_out_of_the_log(caplog, monkeypatch):
    class Encryptor:
        def decrypt(self, value):
            raise _Boom("MARKER-key-bytes")

    monkeypatch.setattr(config_resolver, "get_encryptor", lambda: Encryptor())
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(config_resolver.DecryptError):
            config_resolver._resolve_from_db("core/smtp_pass", {"core/smtp_pass": ("cipher", True)}, strict=True)
        assert config_resolver._resolve_from_db("core/smtp_pass", {"core/smtp_pass": ("cipher", True)}) == (None, False)
    assert "MARKER" not in caplog.text and "Traceback" not in caplog.text
    assert "core/smtp_pass" in caplog.text


def test_a_failed_overrides_query_logs_no_text_of_the_error(caplog):
    class Conn:
        def cursor(self):
            raise _Boom("MARKER-query-and-value")

    with caplog.at_level(logging.DEBUG):
        assert config_resolver.load_db_overrides(Conn()) == {}
    assert "MARKER" not in caplog.text and "Traceback" not in caplog.text


def test_strict_defaults_keep_an_absent_file_apart_from_a_malformed_one(tmp_path):
    assert config_resolver.read_config_defaults(tmp_path, strict=True) == {}
    (tmp_path / "config.json").write_text("{not json")
    assert config_resolver.read_config_defaults(tmp_path) == {}  # lenient readers are unchanged
    with pytest.raises(ValueError):
        config_resolver.read_config_defaults(tmp_path, strict=True)
    (tmp_path / "config.json").write_text("[1]")
    with pytest.raises(ValueError):
        config_resolver.read_config_defaults(tmp_path, strict=True)


def test_a_lenient_read_does_not_hide_a_bad_file_from_a_later_strict_read(tmp_path):
    (tmp_path / "config.json").write_text("[]")
    config_resolver.read_config_defaults(tmp_path)  # the lenient caller comes first
    with pytest.raises(ValueError):
        config_resolver.read_config_defaults(tmp_path, strict=True)
    (tmp_path / "config.json").write_text('{"a": 1}')
    assert config_resolver.read_config_defaults(tmp_path, strict=True) == {"a": 1}
