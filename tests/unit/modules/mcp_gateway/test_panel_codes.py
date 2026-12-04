"""Every code a connector API or the toolbox can return has a panel message in each language (I18N-1)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import agento

MODULE = Path(agento.__file__).parent / "modules" / "mcp_gateway"
LANGUAGES = ("en", "pl")


def _codes() -> set[str]:
    codes = {"toolbox_unavailable"}  # `service._admin_call` answers it when the toolbox is down
    for path in (MODULE / "src").glob("*.py"):
        text = path.read_text()
        codes |= set(re.findall(r'_bad\(\s*"([A-Za-z_]+)"', text))
        codes |= set(re.findall(r'ConnectorError\([^)]*code="([A-Za-z_]+)"', text))
    for path in (MODULE / "toolbox").glob("*.js"):
        codes |= set(re.findall(r"'(connector_[a-z_]+|sync_in_progress|result_too_large)'", path.read_text()))
    return codes


def test_the_scan_finds_the_codes():
    codes = _codes()
    assert {"CONNECTOR_EXISTS", "CONNECTOR_NAME_CONFLICT", "connector_egress_denied", "sync_in_progress"} <= codes


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_code_has_a_panel_message(language):
    catalog = json.loads((MODULE / "i18n" / f"{language}.json").read_text())
    missing = sorted(c for c in _codes() if not catalog.get(f"error.{c}"))
    assert missing == [], f"codes with no {language} panel message: {missing}"


def test_a_polish_message_differs_from_the_english_one():
    en, pl = (json.loads((MODULE / "i18n" / f"{lang}.json").read_text()) for lang in LANGUAGES)
    same = sorted(k for k in en if k.startswith("error.") and en[k] == pl.get(k))
    assert same == []
