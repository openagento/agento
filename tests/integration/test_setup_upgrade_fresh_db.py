"""The real `setup:upgrade` runs end to end on a fresh database (migrations, then every data patch).

A unit test of one patch class cannot see a patch that the engine cannot order or run
(a missing `require()` made `setup:upgrade` crash on every fresh install).
"""
from __future__ import annotations

import logging

import pytest

from agento.framework.module_discovery import scan_all_modules
from agento.framework.module_loader import patch_declarations
from agento.framework.module_status import filter_enabled
from agento.framework.setup import CORE_MODULES_DIR, setup_upgrade

from .conftest import TEST_DB, _db_connection, _root_connection

FRESH_DB = f"{TEST_DB}_setup_fresh"


@pytest.fixture
def fresh_db():
    root = _root_connection()
    with root.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {FRESH_DB}")
        cur.execute(f"CREATE DATABASE {FRESH_DB} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    yield FRESH_DB
    with root.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {FRESH_DB}")
    root.close()


def test_setup_upgrade_runs_every_declared_data_patch(fresh_db, tmp_path):
    conn = _db_connection(fresh_db, autocommit=False)
    try:
        result = setup_upgrade(conn, logging.getLogger("test"), skip_onboarding=True, user_dir=str(tmp_path))
        with conn.cursor() as cur:
            cur.execute("SELECT module, name FROM data_patch")
            applied = {f"{r['module']}/{r['name']}" for r in cur.fetchall()}
    finally:
        conn.close()
    declared = {f"{m.name}/{p['name']}" for m in filter_enabled(scan_all_modules(CORE_MODULES_DIR, str(tmp_path)))
                for p in patch_declarations(m.data_patches)[0]}
    reported = {f"{m}/{n}" for m, names in result.data_patches.items() for n in names}
    assert declared and applied == declared  # a patch left out of both the run and the record cannot hide
    assert reported <= applied
    assert "agent_view/RemoveDirectMcpServers" in applied
