"""E1.5 framework tables: the migrated schema accepts and rejects the shared fixture's rows,
and a fresh install from 000_init.sql builds the same tables."""
from __future__ import annotations

import json
from pathlib import Path

import pymysql
import pytest

import agento.framework as fw
from agento.framework.migrate import apply_migration

from .conftest import TEST_DB, _load_fixture, _root_connection, _test_connection

ROWS = _load_fixture("auth_context_v1.json")["table_rows"]
TABLES = ("user", "session", "launch", "role_grant")
MISSING_ID = 999_999_999


@pytest.fixture
def scope():
    conn = _test_connection(autocommit=True)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO workspace (code, label) VALUES ('e15-ws', 'e15')")
        workspace_id = cur.lastrowid
        cur.execute(
            "INSERT INTO agent_view (workspace_id, code, label) VALUES (%s, 'e15-av', 'e15')",
            (workspace_id,),
        )
        agent_view_id = cur.lastrowid
        cur.execute("INSERT INTO `user` (username, role) VALUES ('e15-owner', 'user')")
        user_id = cur.lastrowid
    yield conn, {"@user": user_id, "@workspace": workspace_id,
                 "@agent_view": agent_view_id, "@missing": MISSING_ID}
    with conn.cursor() as cur:
        cur.execute("DELETE FROM workspace WHERE id = %s", (workspace_id,))
        cur.execute("DELETE FROM `user`")
        cur.execute("DELETE FROM role_grant")
    conn.close()


def _insert(cur, table, row, refs):
    values = []
    for v in row.values():
        if isinstance(v, str) and v.startswith("@"):
            v = refs[v]
        elif isinstance(v, list):
            v = json.dumps(v)
        values.append(v)
    columns = ", ".join(f"`{c}`" for c in row)
    marks = ", ".join(["%s"] * len(row))
    cur.execute(f"INSERT INTO `{table}` ({columns}) VALUES ({marks})", values)


@pytest.mark.parametrize(
    "table,case",
    [(t, c) for t in TABLES for c in ROWS[t]],
    ids=[f"{t}: {c['why']}" for t in TABLES for c in ROWS[t]],
)
def test_fixture_row(scope, table, case):
    conn, refs = scope
    with conn.cursor() as cur:
        if case["valid"]:
            _insert(cur, table, case["row"], refs)
        else:
            with pytest.raises((pymysql.IntegrityError, pymysql.OperationalError)):
                _insert(cur, table, case["row"], refs)


@pytest.mark.parametrize(("parent", "ref", "children"), [
    pytest.param("`user`", "@user", ("session", "launch"), id="user-takes-sessions-and-launches"),
    pytest.param("agent_view", "@agent_view", ("launch", "role_grant"), id="agent-view-takes-launches-and-grants"),
])
def test_deleting_a_parent_takes_its_children(scope, parent, ref, children):
    conn, refs = scope
    with conn.cursor() as cur:
        for child in children:
            _insert(cur, child, ROWS[child][0]["row"], refs)
        cur.execute(f"DELETE FROM {parent} WHERE id = %s", (refs[ref],))
        cur.execute("SELECT " + " + ".join(f"(SELECT COUNT(*) FROM {c})" for c in children) + " AS n")
        assert cur.fetchone()["n"] == 0


def test_a_role_with_users_cannot_be_deleted_and_its_grants_go_with_it(scope):
    conn, refs = scope
    with conn.cursor() as cur:
        cur.execute("INSERT INTO role (code, label) VALUES ('e15_role', 'E15 role')")
        cur.execute("INSERT INTO `user` (username, role) VALUES ('e15-member', 'e15_role')")
        _insert(cur, "role_grant", {"role": "e15_role", "grant_kind": "tool", "name": "t",
                                    "agent_view_id": "@agent_view"}, refs)
        with pytest.raises(pymysql.IntegrityError):
            cur.execute("DELETE FROM role WHERE code = 'e15_role'")
        cur.execute("DELETE FROM `user` WHERE username = 'e15-member'")
        cur.execute("DELETE FROM role WHERE code = 'e15_role'")
        cur.execute("SELECT COUNT(*) AS n FROM role_grant WHERE role = 'e15_role'")
        assert cur.fetchone()["n"] == 0
        cur.execute("SELECT code FROM role ORDER BY code")
        assert [r["code"] for r in cur.fetchall()] == ["admin", "user"]


def test_capability_and_audit_take_a_string_version_id():
    version = ROWS["launch"][0]["row"]["version_id"]
    conn = _test_connection(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO toolbox_capability (token_hash, kind, expires_at, app_version_id) "
                "VALUES (%s, 'miniapp', NOW() + INTERVAL 1 MINUTE, %s)", ("9" * 64, version))
            cur.execute(
                "INSERT INTO tool_invocation (execution_id, transport, tool_name, args_sha256, "
                "app_version_id, outcome) VALUES (UUID(), 'invoke', 't', %s, %s, 'pending')",
                ("0" * 64, version))
            cur.execute("SELECT app_version_id FROM toolbox_capability WHERE token_hash = %s", ("9" * 64,))
            assert cur.fetchone()["app_version_id"] == version
            cur.execute("DELETE FROM tool_invocation WHERE app_version_id = %s", (version,))
    finally:
        conn.close()


def _legacy_job_names(rows):
    """A migrated `job` keeps the names it had as `jobs` (`fk_jobs_schedule`, `idx_jobs_dequeue`);
    000_init.sql spells them `job_`. Same keys, so the parity check reads them as one name."""
    return sorted(tuple(v.replace("_jobs_", "_job_") if isinstance(v, str) else v for v in row) for row in rows)


def _columns(database):
    conn = _root_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT "
                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                "AND TABLE_NAME IN ('role', 'user', 'session', 'launch', 'role_grant', "
                "'toolbox_capability', 'tool_invocation', 'job', 'user_identity', 'identity_relink') "
                "ORDER BY TABLE_NAME, ORDINAL_POSITION",
                (database,))
            columns = cur.fetchall()
            cur.execute(
                "SELECT TABLE_NAME, CONSTRAINT_NAME, CONSTRAINT_TYPE FROM "
                "information_schema.TABLE_CONSTRAINTS WHERE TABLE_SCHEMA = %s "
                "ORDER BY TABLE_NAME, CONSTRAINT_NAME", (database,))
            constraints = [c for c in cur.fetchall()
                           if c[0] in ("role", "job", "user_identity", "identity_relink", *TABLES)]
            cur.execute(
                "SELECT TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX, COLUMN_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN ('job', 'user_identity', 'identity_relink') "
                "ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX", (database,))
            indexes = cur.fetchall()
        return columns, _legacy_job_names(constraints), _legacy_job_names(indexes)
    finally:
        conn.close()


def test_fresh_install_matches_the_migrated_schema():
    fresh = f"{TEST_DB}_init"
    init = Path(fw.__file__).parent / "sql" / "init" / "000_init.sql"
    root = _root_connection()
    try:
        with root.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {fresh}")
            cur.execute(f"CREATE DATABASE {fresh} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        root.select_db(fresh)
        apply_migration(root, "000_init", init)
        assert _columns(fresh) == _columns(TEST_DB)
    finally:
        with root.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {fresh}")
        root.close()


def test_065_replays_after_lost_marker():
    """A crash after the DDL but before the marker re-runs 065: every statement is skipped
    or a no-op, the marker comes back and the tables are unchanged."""
    path = Path(fw.__file__).parent / "sql" / "065_requester_user.sql"
    conn = _test_connection(autocommit=True)

    def shapes():
        with conn.cursor() as cur:
            out = []
            for table in ("job", "user_identity", "identity_relink"):
                cur.execute(f"SHOW CREATE TABLE {table}")
                out.append(cur.fetchone()["Create Table"])
        return out

    try:
        before = shapes()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM schema_migration WHERE version = '065_requester_user'")
        apply_migration(conn, "065_requester_user", path)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM schema_migration WHERE version = '065_requester_user'")
            assert cur.fetchone()["n"] == 1
        assert shapes() == before
    finally:
        conn.close()
