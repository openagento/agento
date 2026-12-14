"""The CLI of the requester -> user link and the cron repair (user:map, user:unmap, user:link-requesters)."""
# ruff: noqa: F811
from __future__ import annotations

import argparse
import json
import threading

import pymysql
import pytest

from agento.framework.access import identity
from agento.framework.cli import access
from agento.framework.scoped_config import Scope

from .access_fixtures import conn, scopes  # noqa: F401 (fixtures)
from .conftest import _test_connection
from .identity_fixtures import bulk_jobs, insert, link_of, links, queued, requester, set_flag, user
from .test_identity import _act, relay  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def flag_on(conn):
    set_flag(conn, True)


def run(conn, cmd, argv):
    parser = argparse.ArgumentParser()
    cmd.configure(parser)
    cmd.run(conn, parser.parse_args(argv))


def pending(conn, *more):
    run(conn, access.UserLinkRequestersCommand(), ["--pending", *more])


def due_now(conn):
    with conn.cursor() as cur:
        cur.execute("UPDATE identity_relink SET next_try_at = NOW()")


def failing_t2(monkeypatch):
    armed = threading.Event()
    real = identity._relink

    def failing(*args, **kwargs):
        if armed.is_set():
            raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")
        return real(*args, **kwargs)

    monkeypatch.setattr(identity, "_relink", failing)
    return armed


def test_user_map_prints_count(conn, scopes, capsys):
    a = user(conn, "a@example.com")
    insert(conn, requester("jira:k"), scopes["av1"])
    run(conn, access.UserMapCommand(), ["a@example.com", "jira:k"])
    run(conn, access.UserUnmapCommand(), ["a@example.com", "jira:k"])
    assert capsys.readouterr().out.splitlines() == ["Mapped jira:k to a@example.com: 1 jobs linked",
                                                    "Unmapped jira:k from a@example.com: 1 jobs moved"]
    assert links() == [None] and a


def test_unmap_unknown_key_fails(conn):
    user(conn, "a@example.com")
    with pytest.raises(SystemExit) as exit_:
        run(conn, access.UserUnmapCommand(), ["a@example.com", "jira:none"])
    assert exit_.value.code == 1


def test_link_requesters_days(conn, scopes, capsys):
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 2, key="jira:k", email="a@example.com", view=scopes["av1"], tag="a")
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av2"], tag="b")
    run(conn, access.UserLinkRequestersCommand(), ["--days", "3", "--dry-run"])
    assert links() == [None, None, None]
    run(conn, access.UserLinkRequestersCommand(), ["--days", "3"])
    assert links() == [a, a, a]
    assert capsys.readouterr().out.splitlines()[-1] == "jira: linked 3, unlinked 0, unchanged 0"


def test_link_requesters_has_no_view_filter(conn):
    with pytest.raises(SystemExit) as exit_:
        run(conn, access.UserLinkRequestersCommand(), ["--days", "3", "--agent-view", "e2-av1"])
    assert exit_.value.code == 2


def test_link_requesters_user_repairs_all_history(conn, scopes):
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av1"], tag="old")
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET created_at = NOW() - INTERVAL 400 DAY")
    run(conn, access.UserLinkRequestersCommand(), ["--user", "a@example.com"])
    assert links() == [a]
    bulk_jobs(conn, 1, key="jira:gone", view=scopes["av1"], link=999_999, tag="gone")
    run(conn, access.UserLinkRequestersCommand(), ["--user", "999999"])
    assert links() == [a, None]


@pytest.mark.parametrize("kind", ["map", "unmap", "rename", "create", "invite", "revoke"])
def test_pending_repairs_t2_failure(conn, scopes, relay, kind, monkeypatch):
    emails = {"map": "a@example.com", "unmap": "a@example.com", "rename": "z@example.com",
              "create": "c@example.com", "invite": "new@example.com", "revoke": "new@example.com"}
    bulk_jobs(conn, 1, key="jira:k", email=emails[kind], view=scopes["av1"], tag="old")
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET created_at = NOW() - INTERVAL 400 DAY")
    armed = failing_t2(monkeypatch)
    _act(conn, kind, armed.set)
    armed.clear()
    due_now(conn)
    pending(conn)
    assert queued() == []
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM job")
        [job] = [r["id"] for r in cur.fetchall()]
    from .test_identity import expected_link

    assert link_of(job) == expected_link(conn, job)
    assert (link_of(job) is None) == (kind == "revoke")


def test_failed_unmap_repairs_to_email_user(conn, scopes, monkeypatch):
    set_flag(conn, False)
    a, b = user(conn, "a@example.com"), user(conn, "b@example.com")
    job = insert(conn, requester("jira:k", "b@example.com"), scopes["av1"])
    identity.map_identity(conn, a, "jira:k", actor=None)
    set_flag(conn, True)
    armed = failing_t2(monkeypatch)
    armed.set()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM user_identity")
        ident = cur.fetchone()["id"]
    identity.unmap_identity(conn, a, ident, actor=None)
    assert link_of(job) is None
    armed.clear()
    due_now(conn)
    pending(conn)
    assert link_of(job) == b


def test_pending_repairs_after_crash(conn, scopes, monkeypatch):
    a = user(conn, "a@example.com")
    job = insert(conn, requester("jira:k"), scopes["av1"])
    with monkeypatch.context() as mp:
        mp.setattr(identity, "_second", lambda *a, **k: (_ for _ in ()).throw(SystemExit(1)))
        with pytest.raises(SystemExit):
            identity.map_identity(conn, a, "jira:k", actor=None)
    assert link_of(job) is None
    due_now(conn)
    pending(conn)
    assert (link_of(job), queued()) == (a, [])


def test_pending_waits_sixty_seconds(conn, scopes, monkeypatch):
    a = user(conn, "a@example.com")
    job = insert(conn, requester("jira:k"), scopes["av1"])
    armed = failing_t2(monkeypatch)
    armed.set()
    identity.map_identity(conn, a, "jira:k", actor=None)
    armed.clear()
    pending(conn)
    assert link_of(job) is None and len(queued()) == 1  # a T2 may still be running: the row is not due yet


def _queue_row(conn, keys=(), emails=(), linked_to=None):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO identity_relink (`keys`, emails, linked_to, next_try_at) VALUES (%s, %s, %s, NOW())",
                    (json.dumps(list(keys)), json.dumps(list(emails)), linked_to))


def test_pending_dry_run_walks_the_queue(conn, scopes, monkeypatch, capsys):
    monkeypatch.setattr(identity, "RELINK_BATCH", 2)
    user(conn, "a@example.com")
    bulk_jobs(conn, 5, key="jira:k", email="a@example.com", view=scopes["av1"], tag="k")
    bulk_jobs(conn, 1, key="jira:j", view=scopes["av1"], tag="j")
    _queue_row(conn, keys=("jira:k",))
    _queue_row(conn, keys=("jira:j",))
    before = queued()
    pending(conn, "--dry-run")
    assert capsys.readouterr().out == "jira: linked 5, unlinked 0, unchanged 1\n"
    assert queued() == before and set(links()) == {None}


def _spy_relink(monkeypatch):
    calls = []
    real = identity.relink

    def spy(cur, **kwargs):
        counts, last = real(cur, **kwargs)
        calls.append((threading.current_thread().name, kwargs.get("start"), last))
        return counts, last

    monkeypatch.setattr(identity, "relink", spy)
    return calls


def test_pending_budget_and_progress(conn, scopes, monkeypatch):
    monkeypatch.setattr(identity, "RELINK_BATCH", 2)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 49, key="jira:k", email="a@example.com", view=scopes["av1"])
    _queue_row(conn, emails=("a@example.com",))
    calls = _spy_relink(monkeypatch)
    pending(conn)
    assert len(calls) == identity.PENDING_BATCHES
    saved = (queued()[0]["value_no"], queued()[0]["last_job_id"])
    assert saved == calls[-1][2]
    pending(conn)
    assert calls[identity.PENDING_BATCHES][1] == saved
    assert queued() == [] and set(links()) == {a}


def test_pending_overlapping_runs_resume(conn, scopes, monkeypatch):
    monkeypatch.setattr(identity, "RELINK_BATCH", 2)
    monkeypatch.setattr(identity, "PENDING_BATCHES", 1)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 6, key="jira:k", email="a@example.com", view=scopes["av1"])
    _queue_row(conn, emails=("a@example.com",))
    calls = _spy_relink(monkeypatch)
    conns = [_test_connection(autocommit=True) for _ in range(2)]
    try:
        workers = [threading.Thread(target=identity.relink_pending, args=(c,), kwargs={"budget": 1}, name=f"w{i}")
                   for i, c in enumerate(conns)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(30)
    finally:
        for c in conns:
            c.close()
    (_, s1, l1), (_, s2, l2) = calls
    assert s1 == (0, 0) and s2 == l1 and l2 > l1  # the second went on from the first one's commit
    pending(conn)
    assert queued() == [] and set(links()) == {a}


def test_pending_failing_row_does_not_block(conn, scopes, monkeypatch):
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av1"])
    _queue_row(conn, keys=("jira:bad",))
    _queue_row(conn, emails=("a@example.com",))
    real = identity.relink

    def failing(cur, **kwargs):
        if kwargs.get("keys") == ("jira:bad",):
            raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")
        return real(cur, **kwargs)

    monkeypatch.setattr(identity, "relink", failing)
    pending(conn)
    [left] = queued()
    assert json.loads(left["keys"]) == ["jira:bad"] and links() == [a]
    with conn.cursor() as cur:
        cur.execute("SELECT next_try_at > NOW() AS later FROM identity_relink")
        assert cur.fetchone()["later"] == 1


def test_link_requesters_follows_view_flag(conn, scopes):
    set_flag(conn, False, scope=Scope.AGENT_VIEW, scope_id=scopes["av2"])
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av1"], tag="a")
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av2"], tag="b")
    run(conn, access.UserLinkRequestersCommand(), ["--days", "1"])
    assert links() == [a, None]


def test_pending_dry_run_reads_only_its_budget(conn, scopes, monkeypatch, capsys):
    for i in range(3):
        bulk_jobs(conn, 1, key=f"jira:k{i}", view=scopes["av1"], tag=f"k{i}")
        _queue_row(conn, keys=(f"jira:k{i}",))
    calls = _spy_relink(monkeypatch)
    identity.relink_pending(conn, dry_run=True, budget=1)
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["²", "٣", "0", "36501", "99999999999", "-1"])
def test_days_refuses_what_is_not_a_plain_count(value):
    with pytest.raises(argparse.ArgumentTypeError):
        access._days(value)


def test_user_flag_with_a_unicode_digit_is_a_name(conn):
    with pytest.raises(SystemExit) as exit_:
        run(conn, access.UserLinkRequestersCommand(), ["--user", "²"])
    assert exit_.value.code == 1


def test_lost_connection_in_t2_still_answers(conn, scopes, monkeypatch):
    a = user(conn, "a@example.com")
    insert(conn, requester("jira:k"), scopes["av1"])
    own = _test_connection(autocommit=True)
    real = identity._relink

    def drop(cur, **kwargs):
        own.close()
        raise pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")

    monkeypatch.setattr(identity, "_relink", drop)
    try:
        identity.map_identity(own, a, "jira:k", actor=None)
    finally:
        monkeypatch.setattr(identity, "_relink", real)
    assert len(queued()) == 1
    due_now(conn)
    pending(conn)
    assert queued() == [] and links() == [a]
