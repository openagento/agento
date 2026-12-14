from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agento.framework.event_manager import ObserverEntry, get_event_manager
from agento.framework.event_manager import clear as clear_event_manager
from agento.framework.events import MigrationAppliedEvent
from agento.framework.migrate import (
    apply_migration,
    get_all_versions,
    get_applied,
    get_pending,
    migrate,
)

SQL_DIR = Path(__file__).resolve().parents[3] / "src" / "agento" / "framework" / "sql"


def _mock_conn(fetchall_return=None):
    """Create a mock pymysql Connection with cursor context manager."""
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchall.return_value = fetchall_return or []
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


class TestGetApplied:
    def test_returns_set_of_versions(self):
        conn, cursor = _mock_conn(fetchall_return=[
            {"version": "001_create_tables"},
            {"version": "002_generalize_jobs"},
        ])

        result = get_applied(conn)

        assert result == {"001_create_tables", "002_generalize_jobs"}
        sql = cursor.execute.call_args[0][0]
        assert "schema_migration" in sql

    def test_empty_table(self):
        conn, _cursor = _mock_conn(fetchall_return=[])

        result = get_applied(conn)

        assert result == set()


class TestGetAllVersions:
    def test_discovers_sql_files(self):
        versions = get_all_versions()

        assert len(versions) >= 5
        names = [v for v, _ in versions]
        assert "001_create_tables" in names
        assert "005_agent_manager" in names

    def test_sorted_by_filename(self):
        versions = get_all_versions()
        names = [v for v, _ in versions]

        assert names == sorted(names)

    def test_paths_exist(self):
        for _, path in get_all_versions():
            assert path.exists()
            assert path.suffix == ".sql"


class TestGetPending:
    @patch("agento.framework.migrate.get_applied")
    @patch("agento.framework.migrate._ensure_migrations_table")
    def test_returns_unapplied_versions(self, mock_ensure, mock_applied):
        mock_applied.return_value = {"001_create_tables", "002_generalize_jobs"}
        conn = MagicMock()

        pending = get_pending(conn)

        versions = [v for v, _ in pending]
        assert "001_create_tables" not in versions
        assert "002_generalize_jobs" not in versions
        assert "003_rename_queued_to_todo" in versions
        assert "005_agent_manager" in versions
        mock_ensure.assert_called_once_with(conn)

    @patch("agento.framework.migrate.get_applied")
    @patch("agento.framework.migrate._ensure_migrations_table")
    def test_empty_when_all_applied(self, mock_ensure, mock_applied):
        all_versions = {v for v, _ in get_all_versions()}
        mock_applied.return_value = all_versions
        conn = MagicMock()

        pending = get_pending(conn)

        assert pending == []


class TestApplyMigration:
    def test_executes_sql_and_records_version(self, tmp_path):
        sql_file = tmp_path / "001_test.sql"
        sql_file.write_text("CREATE TABLE foo (id INT);\nCREATE TABLE bar (id INT);")
        conn, cursor = _mock_conn()

        apply_migration(conn, "001_test", sql_file)

        # 2 CREATE statements + 1 INSERT into schema_migration
        assert cursor.execute.call_count == 3
        insert_call = cursor.execute.call_args_list[-1]
        assert "schema_migration" in insert_call[0][0]
        assert insert_call[0][1] == ("001_test", "framework")
        conn.commit.assert_called_once()

    def test_strips_comments_before_splitting(self, tmp_path):
        """Comments with semicolons must not break statement splitting."""
        sql_file = tmp_path / "002_test.sql"
        sql_file.write_text(
            "-- Run manually on existing databases; 001 has the new schema.\n"
            "ALTER TABLE foo ADD COLUMN bar INT;\n"
            "ALTER TABLE foo ADD COLUMN baz INT;"
        )
        conn, cursor = _mock_conn()

        apply_migration(conn, "002_test", sql_file)

        # 2 ALTERs + 1 INSERT into schema_migration
        assert cursor.execute.call_count == 3

    def test_skips_ignorable_alter_errors(self, tmp_path):
        import pymysql.err

        sql_file = tmp_path / "003_test.sql"
        sql_file.write_text("ALTER TABLE foo ADD COLUMN bar INT;")
        conn, cursor = _mock_conn()

        # First execute raises "Duplicate column name"
        cursor.execute.side_effect = [
            pymysql.err.OperationalError(1060, "Duplicate column name 'bar'"),
            None,  # INSERT into schema_migration
        ]

        apply_migration(conn, "003_test", sql_file)

        # Still records the migration as applied
        conn.commit.assert_called_once()

    def test_raises_on_real_errors(self, tmp_path):
        import pymysql.err

        sql_file = tmp_path / "004_test.sql"
        sql_file.write_text("INVALID SQL STATEMENT;")
        conn, cursor = _mock_conn()

        cursor.execute.side_effect = pymysql.err.OperationalError(1064, "You have an error in your SQL syntax")

        with pytest.raises(pymysql.err.OperationalError):
            apply_migration(conn, "004_test", sql_file)

    def test_migration_022_idempotent_on_duplicate_column(self, tmp_path):
        """Re-running 022 after partial application must not crash."""
        import pymysql.err

        from agento.framework.migrate import apply_migration

        sql_file = tmp_path / "022_oauth_token_type_priority.sql"
        sql_file.write_text(
            "ALTER TABLE oauth_token ADD COLUMN type VARCHAR(32) NOT NULL DEFAULT 'oauth';"
        )
        conn, cursor = _mock_conn()
        cursor.execute.side_effect = [
            pymysql.err.OperationalError(1060, "Duplicate column name 'type'"),
            None,  # INSERT into schema_migration
        ]
        apply_migration(conn, "022_oauth_token_type_priority", sql_file)
        conn.commit.assert_called_once()

    def test_migration_024_uses_microsecond_used_at(self):
        sql_file = SQL_DIR / "024_oauth_token_used_at_precision.sql"
        sql = sql_file.read_text()
        assert "MODIFY COLUMN used_at DATETIME(6) NULL" in sql
        assert "idx_oauth_token_pool_select" in sql

    @pytest.mark.parametrize("needles", [
        pytest.param(("toolbox_mcp_calls INT DEFAULT NULL", "('021_job_toolbox_mcp_calls')"),
                     id="021-toolbox-mcp-calls"),
        pytest.param(("toolbox_mcp_connected BOOLEAN DEFAULT NULL", "('025_job_toolbox_mcp_connected')"),
                     id="025-toolbox-mcp-connected"),
        pytest.param(("requester_key VARCHAR(255) ", "requester_email VARCHAR(320) ",  # 065 adds the collation
                      "requester_trust VARCHAR(32) NOT NULL DEFAULT 'claimed'", "requester_meta JSON NULL",
                      "KEY idx_job_requester_key (requester_key)",
                      "KEY idx_job_requester_email (requester_email)", "('026_job_requester')"),
                     id="026-job-requester"),
        pytest.param(("error_source ENUM('auto','operator') NULL DEFAULT NULL",
                      "lease_owner VARCHAR(64) NULL DEFAULT NULL", "leased_until DATETIME NULL DEFAULT NULL",
                      "('034_credential_error_source_and_refresh_lease')"),
                     id="034-error-source-and-refresh-lease"),
        pytest.param(("CREATE TABLE toolbox_capability", "uk_toolbox_capability_hash (token_hash)",
                      "fk_toolbox_capability_view", "('035_toolbox_capability')"),
                     id="035-toolbox-capability"),
        pytest.param(("limits JSON NULL,", "limits_at DATETIME NULL,",
                      "CREATE TABLE IF NOT EXISTS credential_login (", "fk_credential_login_credential",
                      "fk_credential_login_user", "('048_credential_login')"),
                     id="048-credential-login"),
        pytest.param(("KEY idx_tool_invocation_run_execution (run_execution_id)",
                      "('049_tool_invocation_run_execution_index')"),
                     id="049-tool-invocation-run-execution-index"),
        pytest.param(("KEY idx_job_auth_wait (status, error_class, id)", "('052_job_auth_wait_index')"),
                     id="052-job-auth-wait-index"),
        pytest.param(("parent_job_id BIGINT UNSIGNED NULL,", "depth TINYINT UNSIGNED NOT NULL DEFAULT 0,",
                      "KEY idx_job_parent (parent_job_id)",
                      "CONSTRAINT fk_job_parent FOREIGN KEY (parent_job_id) REFERENCES job(id) ON DELETE SET NULL",
                      "('053_job_parent_depth')"),
                     id="053-job-parent-depth"),
        pytest.param(("CREATE TABLE IF NOT EXISTS thread (", "UNIQUE KEY uq_thread_ref (agent_view_id, ref_hash)",
                      "UNIQUE KEY uq_thread_key (`key`)", "thread_id BIGINT UNSIGNED NULL,",
                      "resume_job_id BIGINT UNSIGNED NULL,", "line_id BIGINT UNSIGNED NULL,",
                      "KEY idx_job_thread (thread_id, depth, status)", "KEY idx_job_resume (resume_job_id)",
                      "KEY idx_job_line (line_id, status)", "KEY idx_job_thread_turn (thread_id, depth, finished_at)",
                      "finished_at TIMESTAMP(6) NULL,", "line_wait TINYINT(1) NOT NULL DEFAULT 0,",
                      "CONSTRAINT fk_job_thread FOREIGN KEY (thread_id) REFERENCES thread(id) ON DELETE SET NULL",
                      "CONSTRAINT fk_job_resume FOREIGN KEY (resume_job_id) REFERENCES job(id) ON DELETE SET NULL",
                      "('054_thread')"),
                     id="054-thread"),
        pytest.param(("CREATE TABLE IF NOT EXISTS tool_catalog (",
                      "tool_name VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL",
                      "UNIQUE KEY uq_tool_source_name (source, tool_name)",
                      "CREATE TABLE IF NOT EXISTS tool_label (", "CREATE TABLE IF NOT EXISTS tool_label_assignment (",
                      "CONSTRAINT fk_tla_tool FOREIGN KEY (tool_id) REFERENCES tool_catalog(id) ON DELETE CASCADE",
                      "('stub-in-test', 'Stub in test', 'stub in test', 1)", "('060_tool_catalog')"),
                     id="060-tool-catalog"),
        pytest.param(("ui_locale VARCHAR(35) NULL,", "('061_user_ui_locale')"), id="061-user-ui-locale"),
        pytest.param(("invited_at DATETIME NULL,", "CREATE TABLE IF NOT EXISTS account_token (",
                      "kind ENUM('reset','invite') NOT NULL,", "UNIQUE KEY uk_account_token_hash (token_hash)",
                      "CONSTRAINT fk_account_token_user FOREIGN KEY (user_id)\n REFERENCES `user` (id) ON DELETE CASCADE",
                      "('063_account_management')"),
                     id="063-account-management"),
        pytest.param(("requester_key VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL,",
                      "requester_email VARCHAR(320) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL,",
                      "requester_user_id INT UNSIGNED NULL,",
                      "KEY idx_job_requester_user (requester_user_id, id),",
                      "CREATE TABLE IF NOT EXISTS user_identity (",
                      "requester_key VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL,",
                      "CREATE TABLE IF NOT EXISTS identity_relink (", "('065_requester_user')"),
                     id="065-requester-user"),
    ])
    def test_fresh_init_includes_the_migration_effect(self, needles):
        # Column alignment in the init DDL is cosmetic, so collapse runs of spaces.
        sql = re.sub(r"[ \t]+", " ", (SQL_DIR / "init" / "000_init.sql").read_text())
        missing = [n for n in needles if n not in sql]
        assert missing == []

    def test_every_framework_migration_is_marked_applied_in_fresh_init(self):
        """The class guard: 000_init.sql is the schema a NEW project starts from, so a
        migration whose marker is missing runs against a schema that already has its effect
        (usually a fatal duplicate DDL), and one marked without being applied is skipped
        forever. Both directions must stay empty — this catches the NEXT migration too, not
        only the one a reviewer named.

        Scope: NAME parity only. It cannot see a migration whose marker is present but whose
        DDL effect is missing from the file, so every migration still needs its own
        effect-specific assertion like the ones above."""
        migrations = {p.stem for p in SQL_DIR.glob("*.sql")}
        init = (SQL_DIR / "init" / "000_init.sql").read_text()
        marked = set(re.findall(r"\('([0-9]{3}_[a-z0-9_]+)'\)", init))
        assert migrations - marked == set(), "migrations with no marker in 000_init.sql"
        assert marked - migrations == set(), "markers in 000_init.sql with no migration file"

    def test_migration_034_adds_error_source_and_refresh_lease_columns(self):
        sql = (SQL_DIR / "034_credential_error_source_and_refresh_lease.sql").read_text()
        assert "ADD COLUMN error_source ENUM('auto','operator') NULL DEFAULT NULL" in sql
        assert "ADD COLUMN lease_owner VARCHAR(64) NULL DEFAULT NULL" in sql
        assert "ADD COLUMN leased_until DATETIME NULL DEFAULT NULL" in sql
        # Separate statements so each converges independently on a drifted DB — the
        # migrator splits on ';' and skips per-statement error 1060.
        assert sql.count("ALTER TABLE credential") == 3
        # NULL defaults are the "migration resurrects nothing" invariant.
        assert "NOT NULL" not in sql

    def test_migration_053_adds_parent_and_depth(self):
        sql = re.sub(r"\s+", " ", (SQL_DIR / "053_job_parent_depth.sql").read_text())
        assert "ADD COLUMN parent_job_id BIGINT UNSIGNED NULL AFTER schedule_id" in sql
        assert "ADD COLUMN depth TINYINT UNSIGNED NOT NULL DEFAULT 0 AFTER parent_job_id" in sql
        assert "ADD KEY idx_job_parent (parent_job_id)" in sql
        assert ("ADD CONSTRAINT fk_job_parent FOREIGN KEY (parent_job_id) REFERENCES job(id) "
                "ON DELETE SET NULL") in sql

    def test_migration_026_adds_requester_columns(self):
        sql = (SQL_DIR / "026_job_requester.sql").read_text()
        assert "ADD COLUMN requester_key" in sql
        assert "ADD COLUMN requester_email" in sql
        assert "ADD COLUMN requester_trust VARCHAR(32) NOT NULL DEFAULT 'claimed'" in sql
        assert "ADD COLUMN requester_meta  JSON NULL" in sql
        assert "CREATE INDEX idx_job_requester_key" in sql
        assert "CREATE INDEX idx_job_requester_email" in sql


class TestMigrate:
    @patch("agento.framework.migrate.apply_migration")
    @patch("agento.framework.migrate.get_pending")
    def test_applies_all_pending(self, mock_pending, mock_apply):
        mock_pending.return_value = [
            ("003_test", Path("/fake/003_test.sql")),
            ("004_test", Path("/fake/004_test.sql")),
        ]
        conn = MagicMock()

        applied = migrate(conn)

        assert applied == ["003_test", "004_test"]
        assert mock_apply.call_count == 2

    @patch("agento.framework.migrate.get_pending")
    def test_returns_empty_when_nothing_pending(self, mock_pending):
        mock_pending.return_value = []
        conn = MagicMock()

        applied = migrate(conn)

        assert applied == []


class _EventCollector:
    events: list = []  # noqa: RUF012

    def execute(self, event: object) -> None:
        _EventCollector.events.append(event)

    @classmethod
    def reset(cls):
        cls.events = []


class TestMigrationEvents:
    def setup_method(self):
        clear_event_manager()
        _EventCollector.reset()

    def teardown_method(self):
        clear_event_manager()

    def test_dispatches_migration_applied(self, tmp_path):
        sql_file = tmp_path / "001_test.sql"
        sql_file.write_text("CREATE TABLE foo (id INT);")
        conn, _ = _mock_conn()

        em = get_event_manager()
        em.register("migration_apply_after", ObserverEntry(name="m", observer_class=_EventCollector))

        apply_migration(conn, "001_test", sql_file)

        assert len(_EventCollector.events) == 1
        evt = _EventCollector.events[0]
        assert isinstance(evt, MigrationAppliedEvent)
        assert evt.version == "001_test"
        assert evt.module == "framework"
        assert evt.path == sql_file

    def test_migration_event_carries_module(self, tmp_path):
        sql_file = tmp_path / "001_init.sql"
        sql_file.write_text("SELECT 1;")
        conn, _ = _mock_conn()

        em = get_event_manager()
        em.register("migration_apply_after", ObserverEntry(name="m", observer_class=_EventCollector))

        apply_migration(conn, "001_init", sql_file, module="jira")

        evt = _EventCollector.events[0]
        assert evt.module == "jira"
