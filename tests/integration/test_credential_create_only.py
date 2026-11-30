"""Integration: an insert-only credential register never overwrites and never deadlocks (AG-90)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agento.framework.agent_manager.credential_store import register_credential
from agento.framework.agent_manager.errors import CredentialLabelTakenError
from agento.framework.db import get_connection

from .conftest import DB_STRESS

pytestmark = DB_STRESS


def _row(int_db_config, scope, label):
    conn = get_connection(int_db_config)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM credential WHERE scope = %s AND label = %s", (scope, label))
            return cur.fetchone()
    finally:
        conn.close()


def _register(int_db_config, **kwargs):
    conn = get_connection(int_db_config)
    try:
        register_credential(conn, "claude", "dup", {"api_key": "k"}, type="api_key", **kwargs)
        conn.commit()
    finally:
        conn.close()


def test_create_only_sets_priority_on_insert(int_db_config):
    _register(int_db_config, create_only=True, priority=7)
    assert _row(int_db_config, "claude", "dup")["priority"] == 7


@pytest.mark.parametrize("enabled", [True, False])
def test_create_only_refuses_an_existing_label(int_db_config, enabled):
    _register(int_db_config)
    conn = get_connection(int_db_config)
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE credential SET enabled = %s WHERE label = 'dup'", (enabled,))
        conn.commit()
    finally:
        conn.close()
    before = _row(int_db_config, "claude", "dup")
    conn = get_connection(int_db_config)
    try:
        with pytest.raises(CredentialLabelTakenError):
            register_credential(conn, "claude", "dup", {"api_key": "other"}, type="api_key", create_only=True)
    finally:
        conn.rollback()
        conn.close()
    after = _row(int_db_config, "claude", "dup")
    assert after["credentials"] == before["credentials"]
    assert bool(after["enabled"]) == enabled


def test_upsert_keeps_priority(int_db_config):
    _register(int_db_config, priority=3)
    _register(int_db_config, priority=9)
    assert _row(int_db_config, "claude", "dup")["priority"] == 3


def test_create_only_concurrent_inserts_one_wins(int_db_config):
    barrier = Barrier(2)

    def attempt():
        conn = get_connection(int_db_config)
        try:
            barrier.wait(timeout=5)
            register_credential(conn, "claude", "dup", {"api_key": "k"}, type="api_key", create_only=True)
            conn.commit()
            return "won"
        except CredentialLabelTakenError:
            conn.rollback()
            return "taken"
        finally:
            conn.close()

    with ThreadPoolExecutor(2) as pool:
        results = sorted(f.result(timeout=30) for f in [pool.submit(attempt), pool.submit(attempt)])
    assert results == ["taken", "won"]
