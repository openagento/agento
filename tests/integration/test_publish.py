"""Integration: Publish idempotency + credential validation (real MySQL)."""
# ruff: noqa: F811
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

import pymysql
import pytest

from agento.framework.job_models import AgentType, Job, JobRequester, RequesterTrust
from agento.framework.publisher import publish
from agento.framework.scoped_config import Scope
from agento.modules.jira.src.channel import publish_cron, publish_todo

from .access_fixtures import conn, scopes  # noqa: F401 (fixtures)
from .conftest import fetch_all_jobs, fetch_job
from .identity_fixtures import insert, link_of, requester, set_flag, user


class TestIdempotency:

    def test_duplicate_cron_publish_rejected(self, int_db_config):
        """Same cron publish within the same minute is rejected (INSERT IGNORE)."""
        logger = logging.getLogger("test")
        now = datetime(2026, 2, 23, 8, 0, 0)

        with patch("agento.modules.jira.src.channel.datetime") as mock_dt:
            mock_dt.now.return_value = now

            first = publish_cron(int_db_config, "AI-3", logger)
            assert first is True

            second = publish_cron(int_db_config, "AI-3", logger)
            assert second is False

        assert len(fetch_all_jobs()) == 1

    def test_different_minute_creates_new_job(self, int_db_config):
        """Cron publish at different minutes creates separate jobs."""
        logger = logging.getLogger("test")

        with patch("agento.modules.jira.src.channel.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 2, 23, 8, 0, 0)
            publish_cron(int_db_config, "AI-3", logger)

            mock_dt.now.return_value = datetime(2026, 2, 23, 8, 1, 0)
            publish_cron(int_db_config, "AI-3", logger)

        assert len(fetch_all_jobs()) == 2

    def test_duplicate_todo_dispatch_rejected_within_hour(self, int_db_config):
        """TODO dispatch is hour-granular — same hour is rejected."""
        logger = logging.getLogger("test")
        now = datetime(2026, 2, 23, 8, 0, 0)

        with patch("agento.modules.jira.src.channel.datetime") as mock_dt:
            mock_dt.now.return_value = now

            first = publish_todo(int_db_config, issue_key=None, logger=logger)
            assert first is True

            second = publish_todo(int_db_config, issue_key=None, logger=logger)
            assert second is False

        assert len(fetch_all_jobs()) == 1


class TestRequesterRoundTrip:
    """Real MySQL round-trip proving the JSON requester_meta persists + rehydrates as a dict."""

    def test_requester_persists_and_rehydrates(self, int_db_config):
        logger = logging.getLogger("test")
        requester = JobRequester(
            key="jira:acct-1",
            email="USER@Example.com",
            trust=RequesterTrust.ACCOUNT,
            meta={"basis": "status_change", "issue_key": "AI-9"},
        )
        inserted = publish(
            int_db_config, AgentType.TODO, "jira", "jira:todo:AI-9:u20260613_0900",
            reference_id="AI-9", logger=logger, requester=requester,
        )
        assert inserted is True

        row = fetch_job(fetch_all_jobs()[0]["id"])
        assert row is not None
        job = Job.from_row(row)
        assert job.requester_key == "jira:acct-1"
        assert job.requester_email == "user@example.com"  # normalized
        assert job.requester_trust is RequesterTrust.ACCOUNT
        assert job.requester_meta == {"basis": "status_change", "issue_key": "AI-9"}
        assert isinstance(job.requester_meta, dict)

    def test_no_requester_defaults_to_null_and_claimed(self, int_db_config):
        logger = logging.getLogger("test")
        inserted = publish(
            int_db_config, AgentType.CRON, "jira", "jira:cron:AI-9:20260613_0900",
            reference_id="AI-9", logger=logger,
        )
        assert inserted is True

        row = fetch_job(fetch_all_jobs()[0]["id"])
        assert row["requester_key"] is None
        assert row["requester_email"] is None
        assert row["requester_trust"] == "claimed"
        assert row["requester_meta"] is None
        job = Job.from_row(row)
        assert job.requester_trust is RequesterTrust.CLAIMED
        assert job.requester_meta is None


class TestCredentials:

    def test_publish_with_wrong_password_raises(self, int_db_config):
        """Publishing with wrong MySQL credentials raises (not silently swallowed)."""
        bad_config = replace(int_db_config, mysql_password="wrong_password")
        logger = logging.getLogger("test")

        with pytest.raises(pymysql.OperationalError):
            publish_cron(bad_config, "AI-3", logger)


# --- Requester -> user link at the INSERT (framework/access/identity.py) ---------------------------


def test_requester_user_linked_on_publish(conn, scopes):
    set_flag(conn, True, scope=Scope.AGENT_VIEW, scope_id=scopes["av1"])
    uid = user(conn, "a@example.com")
    job = insert(conn, requester("jira:acc-a", "a@example.com", display_name="Ann"), scopes["av1"])
    assert link_of(job) == uid


def test_claimed_email_not_linked_on_publish(conn, scopes):
    set_flag(conn, True)
    user(conn, "a@example.com")
    job = insert(conn, requester("x:1", "a@example.com", RequesterTrust.CLAIMED), scopes["av1"])
    assert link_of(job) is None


@pytest.mark.parametrize(("settings", "view", "linked"), [
    pytest.param(((Scope.WORKSPACE, "ws1", True), (Scope.AGENT_VIEW, "av1", False)), "av1", False,
                 id="view-off-wins-over-workspace-on"),
    pytest.param(((Scope.DEFAULT, None, True),), None, True, id="null-view-uses-default"),
    pytest.param((), "av1", False, id="default-is-off"),
])
def test_link_flag_scope(conn, scopes, settings, view, linked):
    for scope, code, on in settings:
        set_flag(conn, on, scope=scope, scope_id=scopes[code] if code else 0)
    uid = user(conn, "a@example.com")
    job = insert(conn, requester("jira:acc-a", "a@example.com"), scopes[view] if view else None)
    assert link_of(job) == (uid if linked else None)


def test_panel_requester_links_without_flag(conn, scopes):
    uid = user(conn, "p@example.com")
    job = insert(conn, requester(f"user:{uid}", None, RequesterTrust.ACCOUNT), scopes["av1"])
    assert link_of(job) == uid
    gone = insert(conn, requester("user:999999", None, RequesterTrust.ACCOUNT), scopes["av1"])
    assert link_of(gone) is None


def test_toolbox_enqueued_job_has_no_link(conn, scopes):
    """job-enqueue.js inserts with no requester column: a follow-up or a sub-agent keeps NULL."""
    set_flag(conn, True)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO job (type, source, agent_view_id, priority, reference_id, idempotency_key,"
                    " status, attempt, max_attempts) VALUES ('followup', 'jira', %s, 50, 'R', 'k-1', 'TODO', 0, 3)",
                    (scopes["av1"],))
        job = cur.lastrowid
    assert link_of(job) is None
