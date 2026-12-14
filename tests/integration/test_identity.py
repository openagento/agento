"""Requester -> user link: relink, mappings, the identity writers and their races (framework/access/identity.py)."""
# ruff: noqa: F811
from __future__ import annotations

import datetime
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pymysql
import pytest

from agento.framework import mail
from agento.framework.access import account_flows, accounts, identity
from agento.framework.access.accounts import AccessError
from tests.unit.framework.test_mail import FakeSMTP, FakeSMTPSSL
from tests.waiting import wait_until

from .access_fixtures import conn, scopes  # noqa: F401 (fixtures)
from .conftest import CONCURRENT_WORKERS_STRESS_TEST, DB_STRESS, _test_connection
from .identity_fixtures import bulk_jobs, insert, link_of, links, queued, requester, set_flag, user

PASSWORD = "correct horse battery"
ORIGIN = "https://panel.example.com"
RELAY = mail.Relay(host="smtp.example.com", port=587, user="u", password="p", from_addr="from@example.com",
                   reply_to="", legacy=False)
ADMIN = None  # the CLI operator


@pytest.fixture(autouse=True)
def flag_on(conn):
    set_flag(conn, True)


@pytest.fixture
def relay(monkeypatch):
    FakeSMTP.log = []
    FakeSMTP.offers_starttls = True
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTPSSL)
    monkeypatch.setattr(mail, "account_setup", lambda c, origin: (RELAY, ORIGIN))
    slots = mail._SLOTS
    yield
    assert wait_until(lambda: slots._value == mail.MAX_QUEUED), "a mail slot leaked"


@pytest.fixture
def audit():
    records: list[dict] = []

    class Catch(logging.Handler):
        def emit(self, record):
            records.append(json.loads(record.getMessage()))

    handler = Catch()
    account_flows.AUDIT.addHandler(handler)
    yield records
    account_flows.AUDIT.removeHandler(handler)


def admin(conn, name="root@example.com"):
    root = accounts.create_user(conn, name, "admin", PASSWORD)
    return (root.id, "admin")


def mapping_id(conn, key):
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM user_identity WHERE requester_key = %s", (key,))
        return cur.fetchone()["id"]


def run_relink(conn, *, cur_wrap=lambda cur: cur, **filters):
    """Every batch, each in its own commit, the way the callers run them."""
    total: dict = {}
    cursor = (0, 0)
    with identity.identity_lock(conn), identity.read_committed(conn):
        if "since" in filters and "until" not in filters:  # as the CLI: the sweep ends at today's last job
            conn.begin()
            with conn.cursor() as cur:
                filters["until"] = identity.sweep_top(cur)
            conn.commit()
        while cursor is not None:
            conn.begin()
            with conn.cursor() as cur:
                counts, cursor = identity.relink(cur_wrap(cur), **filters, start=cursor)
            conn.rollback() if filters.get("dry_run") else conn.commit()
            identity.merge_counts(total, counts)
    return total, cursor


def expected_link(conn, job_id):
    """``decide`` on today's state, for one job."""
    with conn.cursor() as cur:
        cur.execute("SELECT requester_key, requester_email, requester_trust, agent_view_id FROM job WHERE id = %s",
                    (job_id,))
        j = cur.fetchone()
        mapped = identity._mapped_user_ids(cur, (j["requester_key"],), lock=False)
        by_email = identity._email_user_ids(cur, (j["requester_email"],), lock=False) if j["requester_email"] else {}
    return identity.decide(j["requester_key"], j["requester_email"], j["requester_trust"],
                           link_on=identity.link_enabled(conn, j["agent_view_id"]), panel_user_id=None,
                           mapped_user_id=mapped.get(j["requester_key"]),
                           email_user_id=by_email.get(j["requester_email"]))


# --- the rule over history ---------------------------------------------------------------------


def test_mapping_wins_over_email(conn, scopes):
    a, b = user(conn, "a@example.com"), user(conn, "b@example.com")
    job = insert(conn, requester("jira:k", "b@example.com"), scopes["av1"])
    assert link_of(job) == b
    _, linked, created = identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    assert (link_of(job), linked, created) == (a, 1, True)
    assert link_of(insert(conn, requester("jira:k", "b@example.com"), scopes["av1"])) == a


def test_unmap_falls_back_to_email(conn, scopes):
    a, b = user(conn, "a@example.com"), user(conn, "b@example.com")
    job = insert(conn, requester("jira:k", "b@example.com"), scopes["av1"])
    identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    assert identity.unmap_identity(conn, a, mapping_id(conn, "jira:k"), actor=ADMIN) == 1
    assert link_of(job) == b


def test_map_relinks_all_history(conn, scopes):
    a = user(conn, "a@example.com")
    jobs = [insert(conn, requester("jira:k"), scopes["av1"]) for _ in range(3)]
    with conn.cursor() as cur:
        for days, job in enumerate(jobs):
            cur.execute("UPDATE job SET created_at = NOW() - INTERVAL %s DAY WHERE id = %s", (days * 30, job))
    row, linked, _ = identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    assert linked == 3 and [link_of(j) for j in jobs] == [a] * 3
    assert row["source"] == "jira" and row["requester_key"] == "jira:k"


def test_map_repeat_same_user_is_not_an_error(conn):
    a = user(conn, "a@example.com")
    first, _, created = identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    again, linked, created_again = identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    assert (created, created_again, linked, again["id"]) == (True, False, 0, first["id"])


def test_map_taken_key_refused(conn):
    a, b = user(conn, "a@example.com"), user(conn, "b@example.com")
    identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    with pytest.raises(AccessError) as err:
        identity.map_identity(conn, b, "jira:k", actor=ADMIN)
    assert err.value.code == "IDENTITY_TAKEN"
    assert queued() == []  # the refused T1 left no repair row


@pytest.mark.parametrize("key", ["user:5", "", "x" * 256, "jira:a\nb"])
def test_map_invalid_key_refused(conn, key):
    a = user(conn, "a@example.com")
    with pytest.raises(AccessError) as err:
        identity.map_identity(conn, a, key, actor=ADMIN)
    assert err.value.code == "REQUESTER_KEY_INVALID"


def test_map_pending_account_refused(conn, relay):
    boss = admin(conn)
    invited = account_flows.invite(conn, "new@example.com", "user", None, actor=boss, panel_origin=ORIGIN)
    with pytest.raises(AccessError) as err:
        identity.map_identity(conn, invited.id, "jira:k", actor=boss)
    assert err.value.code == "ACCOUNT_PENDING"


def test_delegated_editor_cannot_map(conn):
    accounts.create_role(conn, "support", "Support")
    accounts.set_role_grants(conn, "support", tools=[], operations=["admin.users.edit"])
    sam = accounts.create_user(conn, "sam@example.com", "support", PASSWORD)
    alice = user(conn, "alice@example.com")
    for target in (alice, sam.id):
        with pytest.raises(AccessError) as err:
            identity.map_identity(conn, target, "jira:k", actor=(sam.id, "support"))
        assert err.value.code == "FORBIDDEN"
    with pytest.raises(AccessError) as err:
        identity.requester_options(conn, "", actor=(sam.id, "support"))
    assert err.value.code == "FORBIDDEN"
    with pytest.raises(AccessError):
        identity.list_identities(conn, alice, actor=(sam.id, "support"))


def test_map_audit_holds_no_key(conn, audit):
    a = user(conn, "a@example.com")
    identity.map_identity(conn, a, "jira:secret-key", actor=ADMIN)
    identity.unmap_identity(conn, a, mapping_id(conn, "jira:secret-key"), actor=ADMIN)
    lines = [r for r in audit if r["event"].startswith("identity_")]
    assert [r["event"] for r in lines] == ["identity_mapped", "identity_unmapped"]
    for line in lines:
        assert line["key_sha"] == identity.key_sha("jira:secret-key")
        assert "secret" not in json.dumps(line) and "@" not in json.dumps(line)


def test_list_identities_own_has_no_job_field(conn, scopes):
    a = user(conn, "a@example.com")
    insert(conn, requester("jira:k", "a@example.com", display_name="Ann"), scopes["av1"])
    identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    [own] = identity.list_identities(conn, a, actor=(a, "user"), own=True)
    assert set(own) == {"id", "requester_key", "source", "created_at"}
    [full] = identity.list_identities(conn, a, actor=ADMIN)
    assert (full["label"], full["source"]) == ("Ann", "jira")
    with pytest.raises(AccessError):
        identity.list_identities(conn, a, actor=(a + 1, "user"), own=True)


# --- the user hooks ------------------------------------------------------------------------------


def test_rename_moves_email_links(conn, scopes):
    a = user(conn, "a@example.com")
    old = insert(conn, requester("jira:x", "a@example.com"), scopes["av1"])
    new = insert(conn, requester("jira:y", "z@example.com"), scopes["av1"])
    account_flows.rename_user(conn, "a@example.com", "z@example.com")
    assert (link_of(old), link_of(new)) == (None, a)


def test_panel_rename_moves_email_links(conn, scopes):
    boss = admin(conn)
    a = user(conn, "a@example.com")
    old = insert(conn, requester("jira:x", "a@example.com"), scopes["av1"])
    new = insert(conn, requester("jira:y", "z@example.com"), scopes["av1"])
    account_flows.edit_user(conn, a, actor=boss, username="z@example.com", current_password=PASSWORD)
    assert (link_of(old), link_of(new)) == (None, a)


def test_create_user_links_past_jobs(conn, scopes):
    job = insert(conn, requester("jira:x", "later@example.com"), scopes["av1"])
    assert link_of(job) is None
    later = accounts.create_user(conn, "later@example.com", "user", PASSWORD, actor=admin(conn))
    assert link_of(job) == later.id


def test_invite_links_past_jobs(conn, scopes, relay):
    job = insert(conn, requester("jira:x", "new@example.com"), scopes["av1"])
    invited = account_flows.invite(conn, "new@example.com", "user", None, actor=admin(conn), panel_origin=ORIGIN)
    assert link_of(job) == invited.id


def test_panel_create_refuses_plain_name(conn):
    boss = admin(conn)
    with pytest.raises(AccessError) as err:
        accounts.create_user(conn, "admin2", "admin", PASSWORD, actor=boss)
    assert err.value.code == "USERNAME_INVALID"
    assert accounts.create_user(conn, "admin2", "admin", PASSWORD).username == "admin2"


def test_revoke_pending_invite_with_linked_jobs(conn, scopes, relay):
    boss = admin(conn)
    job = insert(conn, requester("jira:x", "new@example.com"), scopes["av1"])
    invited = account_flows.invite(conn, "new@example.com", "user", None, actor=boss, panel_origin=ORIGIN)
    assert link_of(job) == invited.id
    account_flows.revoke(conn, invited.id, actor=boss)
    assert link_of(job) is None
    again = accounts.create_user(conn, "new@example.com", "user", PASSWORD, actor=boss)
    assert link_of(job) == again.id


# --- relink mechanics ------------------------------------------------------------------------------


def test_relink_without_filter_raises(conn):
    with identity.identity_lock(conn), identity.read_committed(conn):
        conn.begin()
        with conn.cursor() as cur, pytest.raises(ValueError):
            identity.relink(cur)
        conn.rollback()


def test_relink_needs_the_lock_and_read_committed(conn):
    with conn.cursor() as cur, pytest.raises(RuntimeError):
        identity.relink(cur, keys=("jira:k",))
    with identity.identity_lock(conn), conn.cursor() as cur, pytest.raises(RuntimeError):
        cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        identity.relink(cur, keys=("jira:k",))


class _Counting:
    """A cursor that counts the relink's candidate reads and its UPDATEs."""

    def __init__(self, cur):
        self._cur, self.selects, self.updates = cur, 0, 0

    def execute(self, sql, params=None):
        if sql.startswith(f"SELECT {identity._JOB_COLUMNS} FROM job"):
            self.selects += 1
        if sql.startswith("UPDATE job SET requester_user_id"):
            self.updates += 1
        return self._cur.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cur, name)


def test_relink_batches(conn, scopes, monkeypatch):
    monkeypatch.setattr(identity, "RELINK_BATCH", 500)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 1201, key="jira:k", email="a@example.com", view=scopes["av1"])
    seen: list[_Counting] = []
    counts, last = run_relink(conn, keys=("jira:k",), cur_wrap=lambda cur: seen.append(_Counting(cur)) or seen[-1])
    # One locking read and one UPDATE per batch: 3 batches.
    assert (sum(c.selects for c in seen), sum(c.updates for c in seen), last) == (3, 3, None)
    assert counts == {"jira": {"linked": 1201, "unlinked": 0, "unchanged": 0}}
    assert set(links()) == {a}


def test_relink_flag_read_once_per_view(conn, scopes, monkeypatch):
    monkeypatch.setattr(identity, "RELINK_BATCH", 2)
    for i, view in enumerate((scopes["av1"], scopes["av2"], None) * 2):
        bulk_jobs(conn, 1, key="jira:k", view=view, tag=f"v{i}")
    calls = []
    real = identity.link_enabled
    monkeypatch.setattr(identity, "link_enabled", lambda c, v: (calls.append(v), real(c, v))[1])
    run_relink(conn, keys=("jira:k",))
    # Three batches of two views each: one read per view in a batch.
    assert sorted(calls, key=str) == sorted([scopes["av1"], scopes["av2"], None] * 2, key=str)


def test_relink_on_repeatable_read_session(conn, scopes):
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    a = user(conn, "a@example.com")
    job = insert(conn, requester("jira:k"), scopes["av1"])
    identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    assert link_of(job) == a
    with conn.cursor() as cur:
        cur.execute("SELECT @@SESSION.transaction_isolation AS iso")
        assert cur.fetchone()["iso"] == "REPEATABLE-READ"


def test_similar_identifiers_never_link(conn, scopes):
    abc = user(conn, "abc@example.com")
    ia = user(conn, "ia@example.com")
    identity.map_identity(conn, abc, "jira:abc", actor=ADMIN)
    upper = insert(conn, requester("jira:Abc"), scopes["av1"])
    accent = insert(conn, requester("jira:äbc"), scopes["av1"])
    email = insert(conn, requester("jira:other", "ïa@example.com"), scopes["av1"])
    assert [link_of(j) for j in (upper, accent, email)] == [None, None, None]
    run_relink(conn, keys=("jira:abc", "jira:Abc", "jira:äbc"), emails=("ia@example.com", "ïa@example.com"))
    assert [link_of(j) for j in (upper, accent, email)] == [None, None, None]
    assert ia not in links()


def test_requester_options_hides_mapped_and_user_keys(conn, scopes):
    a = user(conn, "a@example.com")
    insert(conn, requester("jira:mapped"), scopes["av1"])
    insert(conn, requester("jira:free", display_name="Free 50%_off"), scopes["av1"])
    insert(conn, requester(f"user:{a}"), scopes["av1"])
    identity.map_identity(conn, a, "jira:mapped", actor=ADMIN)
    assert [o["requester_key"] for o in identity.requester_options(conn, "", actor=ADMIN)] == ["jira:free"]
    assert identity.requester_options(conn, "50%_", actor=ADMIN)[0]["label"] == "Free 50%_off"
    assert identity.requester_options(conn, "fre_", actor=ADMIN) == []  # metacharacters are escaped
    assert identity.requester_options(conn, "zzz", actor=ADMIN) == []


# --- T2 fails --------------------------------------------------------------------------------------


def _act(conn, kind, arm):
    """Run one identity writer, its setup first; ``arm()`` right before the action under test. Answer
    (user id, the targets its repair row must hold)."""
    boss = admin(conn)
    if kind in ("map", "unmap", "rename"):
        a = user(conn, "a@example.com")
    if kind == "unmap":
        with conn.cursor() as cur:
            cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (a,))
    if kind == "revoke":
        invited = account_flows.invite(conn, "new@example.com", "user", None, actor=boss, panel_origin=ORIGIN)
        with conn.cursor() as cur:
            cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (invited.id,))
    arm()
    if kind == "map":
        assert identity.map_identity(conn, a, "jira:k", actor=boss)[1] == 0
        return a, (["jira:k"], [], None)
    if kind == "unmap":
        assert identity.unmap_identity(conn, a, mapping_id(conn, "jira:k"), actor=boss) == 0
        return a, (["jira:k"], [], None)
    if kind == "rename":
        account_flows.rename_user(conn, "a@example.com", "z@example.com")
        return a, ([], ["a@example.com", "z@example.com"], None)
    if kind == "create":
        return accounts.create_user(conn, "c@example.com", "user", PASSWORD, actor=boss).id, \
            ([], ["c@example.com"], None)
    if kind == "invite":
        invited = account_flows.invite(conn, "new@example.com", "user", None, actor=boss, panel_origin=ORIGIN)
        return invited.id, ([], ["new@example.com"], None)
    account_flows.revoke(conn, invited.id, actor=boss)
    return invited.id, (["jira:k"], ["new@example.com"], invited.id)


@pytest.mark.parametrize("kind", ["map", "unmap", "rename", "create", "invite", "revoke"])
def test_t2_failure_queues_repair(conn, scopes, relay, audit, kind, monkeypatch, caplog):
    armed = threading.Event()
    real = identity._relink

    def failing(*args, **kwargs):
        if armed.is_set():
            raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")
        return real(*args, **kwargs)

    monkeypatch.setattr(identity, "_relink", failing)
    caplog.set_level(logging.WARNING, logger="agento.framework.access.identity")
    user_id, (keys, emails, linked_to) = _act(conn, kind, armed.set)
    [row] = queued()
    assert (json.loads(row["keys"]), sorted(json.loads(row["emails"])), row["linked_to"]) == \
        (keys, sorted(emails), linked_to)
    [warning] = [r.getMessage() for r in caplog.records if "identity relink failed" in r.getMessage()]
    assert warning == f"identity relink failed: kind={kind} user_id={user_id}"
    event = {"map": "identity_mapped", "unmap": "identity_unmapped", "rename": "user_renamed",
             "invite": "invite_sent", "revoke": "invite_revoked"}.get(kind)
    assert event is None or event in [r["event"] for r in audit]


def test_crash_between_t1_and_t2_leaves_row(conn):
    a = user(conn, "a@example.com")

    def crash(*args, **kwargs):
        raise SystemExit(1)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(identity, "_second", crash)
        with pytest.raises(SystemExit):
            identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    [row] = queued()
    assert json.loads(row["keys"]) == ["jira:k"]
    assert mapping_id(conn, "jira:k")  # T1 stays committed
    with conn.cursor() as cur:
        # Named locks are server-wide: another test worker may hold it, so ask only whether this session does.
        cur.execute("SELECT IS_USED_LOCK(%s) <=> CONNECTION_ID() AS held", (identity.LOCK,))
        assert cur.fetchone()["held"] == 0


# --- races -----------------------------------------------------------------------------------------


def _pause_in(monkeypatch, name: str, thread_name: str, *, when=lambda *a, **k: True):
    """Make ``identity.<name>`` stop in the thread ``thread_name`` until released."""
    reached, release = threading.Event(), threading.Event()
    real = getattr(identity, name)

    def paused(*args, **kwargs):
        if threading.current_thread().name == thread_name and when(*args, **kwargs) and not reached.is_set():
            reached.set()
            assert release.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(identity, name, paused)
    return reached, release


def _thread(name, target):
    errors: list[BaseException] = []

    def run():
        try:
            target()
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=run, name=name)
    t.start()
    return t, errors


def _lock_waits(*conns) -> int:
    """Row lock waits between these connections only: another test's wait on the server does not count."""
    ids = [c.thread_id() for c in conns]
    marks = ", ".join(["%s"] * len(ids))
    c = _test_connection(autocommit=True)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM performance_schema.data_lock_waits w"
                        " JOIN performance_schema.threads r ON r.THREAD_ID = w.REQUESTING_THREAD_ID"
                        " JOIN performance_schema.threads b ON b.THREAD_ID = w.BLOCKING_THREAD_ID"
                        f" WHERE r.PROCESSLIST_ID IN ({marks}) AND b.PROCESSLIST_ID IN ({marks})", (*ids, *ids))
            return cur.fetchone()["n"]
    finally:
        c.close()


def test_unmap_during_relink_is_not_undone(conn, scopes):
    a = user(conn, "a@example.com")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (a,))
    bulk_jobs(conn, 3, key="jira:k", view=scopes["av1"])
    ident = mapping_id(conn, "jira:k")
    other = _test_connection(autocommit=True)
    try:
        with identity.identity_lock(conn), identity.read_committed(conn):
            conn.begin()
            with conn.cursor() as cur:
                identity.relink(cur, keys=("jira:k",))
            unmap, errors = _thread("B", lambda: identity.unmap_identity(other, a, ident, actor=ADMIN))
            assert unmap.is_alive()
            conn.commit()
        unmap.join(30)
        assert not errors
    finally:
        other.close()
    assert a not in links()


def test_unmap_during_publish_is_not_undone(conn, scopes, monkeypatch):
    a = user(conn, "a@example.com")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (a,))
    ident = mapping_id(conn, "jira:k")
    reached, release = _pause_in(monkeypatch, "decide", "A")
    pub, unmapper = _test_connection(autocommit=True), _test_connection(autocommit=True)
    try:
        publish, perr = _thread("A", lambda: insert(pub, requester("jira:k"), scopes["av1"]))
        assert reached.wait(10)
        unmap, uerr = _thread("B", lambda: identity.unmap_identity(unmapper, a, ident, actor=ADMIN))
        assert wait_until(lambda: _lock_waits(pub, unmapper) > 0)
        release.set()
        publish.join(30), unmap.join(30)
        assert not perr and not uerr
    finally:
        pub.close(), unmapper.close()
    assert a not in links()


@pytest.mark.parametrize("isolation", ["READ COMMITTED", "REPEATABLE READ"])
def test_publish_paused_after_missing_key_lookup(conn, scopes, monkeypatch, isolation):
    user(conn, "e@example.com")
    m = user(conn, "m@example.com")
    reached, release = _pause_in(monkeypatch, "decide", "A", when=lambda *a, **k: k.get("mapped_user_id") is None)
    pub, mapper = _test_connection(autocommit=True), _test_connection(autocommit=True)
    try:
        with pub.cursor() as cur:
            cur.execute(f"SET SESSION TRANSACTION ISOLATION LEVEL {isolation}")
        publish, perr = _thread("A", lambda: insert(pub, requester("jira:k", "e@example.com"), scopes["av1"]))
        assert reached.wait(10)
        mapping, merr = _thread("B", lambda: identity.map_identity(mapper, m, "jira:k", actor=ADMIN))
        assert wait_until(lambda: _lock_waits(pub, mapper) > 0)  # RC: T2 waits on A's row; RR: T1 waits on A's gap
        release.set()
        publish.join(30), mapping.join(30)
        assert not perr and not merr
    finally:
        pub.close(), mapper.close()
    assert links() == [m]


def test_rename_sees_publish_committed_before_its_lock(conn, scopes, monkeypatch):
    user(conn, "a@example.com")
    reached, release = threading.Event(), threading.Event()
    real = account_flows._lock_users

    def paused(*args, **kwargs):
        if threading.current_thread().name == "B" and not reached.is_set():
            reached.set()
            assert release.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(account_flows, "_lock_users", paused)
    renamer = _test_connection(autocommit=True)
    try:
        rename, errors = _thread("B", lambda: account_flows.rename_user(renamer, "a@example.com", "z@example.com"))
        assert reached.wait(10)
        job = insert(conn, requester("jira:x", "a@example.com"), scopes["av1"])
        release.set()
        rename.join(30)
        assert not errors
    finally:
        renamer.close()
    assert link_of(job) is None


def test_map_and_rename_cross_do_not_deadlock(conn, scopes):
    a = user(conn, "a@example.com")
    b = user(conn, "b@example.com")
    bulk_jobs(conn, 20, key="jira:k", email="b@example.com", view=scopes["av1"])
    names = ["b@example.com", "b2@example.com"]
    c1, c2 = _test_connection(autocommit=True), _test_connection(autocommit=True)
    try:
        for i in range(20):
            identity.map_identity(conn, a, "jira:k", actor=ADMIN)
            ident = mapping_id(conn, "jira:k")
            with ThreadPoolExecutor(2) as pool:
                done = [pool.submit(identity.unmap_identity, c1, a, ident, actor=ADMIN),
                        pool.submit(account_flows.rename_user, c2, names[i % 2], names[(i + 1) % 2])]
                for f in done:
                    f.result(30)
    finally:
        c1.close(), c2.close()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM job")
        ids = [r["id"] for r in cur.fetchall()]
    assert links() == [expected_link(conn, j) for j in ids]
    assert b in links() or set(links()) == {None}


def test_relink_does_not_block_other_publishes(conn, scopes):
    bulk_jobs(conn, 10_000, key="jira:other", email="o@example.com", view=scopes["av1"], tag="o")
    bulk_jobs(conn, 100, key="jira:k", view=scopes["av1"], tag="k")
    user(conn, "a@example.com")
    pub = _test_connection(autocommit=True)
    try:
        with pub.cursor() as cur:
            cur.execute("SET SESSION innodb_lock_wait_timeout = 1")
        with identity.identity_lock(conn), identity.read_committed(conn):
            conn.begin()
            with conn.cursor() as cur:
                identity.relink(cur, keys=("jira:k",))
                cur.execute("SELECT LOCK_MODE FROM performance_schema.data_locks"
                            " WHERE THREAD_ID = PS_CURRENT_THREAD_ID() AND LOCK_TYPE = 'RECORD'")
                modes = {r["LOCK_MODE"] for r in cur.fetchall()}
            for i in range(20):
                insert(pub, requester(f"jira:p{i}", f"p{i}@example.com"), scopes["av1"])
                insert(pub, requester("jira:other", "o@example.com"), scopes["av1"])
            conn.rollback()
    finally:
        pub.close()
    assert modes and all("REC_NOT_GAP" in m for m in modes), modes


def _record_locks(cur) -> list[int]:
    cur.execute("SELECT LOCK_DATA FROM performance_schema.data_locks WHERE THREAD_ID = PS_CURRENT_THREAD_ID()"
                " AND LOCK_TYPE = 'RECORD' AND OBJECT_NAME = 'job' AND INDEX_NAME = 'PRIMARY'")
    return sorted(int(r["LOCK_DATA"]) for r in cur.fetchall())


def test_relink_batch_locks_one_value(conn, scopes, monkeypatch):
    """A batch is one value's next rows, at most RELINK_BATCH, locked in id order; the next value waits (SCL-1)."""
    monkeypatch.setattr(identity, "RELINK_BATCH", 4)
    for i in range(6):
        bulk_jobs(conn, 1, key="jira:k", view=scopes["av1"], tag=f"k{i}")
        bulk_jobs(conn, 1, key="jira:e", email="a@example.com", view=scopes["av1"], tag=f"e{i}")
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM job WHERE requester_key = 'jira:k' ORDER BY id")
        k_ids = [r["id"] for r in cur.fetchall()]
    starts = []
    with identity.identity_lock(conn), identity.read_committed(conn):
        cursor = (0, 0)
        while cursor is not None:
            conn.begin()
            with conn.cursor() as cur:
                _, cursor = identity.relink(cur, keys=("jira:k",), emails=("a@example.com",), start=cursor)
                if not starts:
                    first = _record_locks(cur)
            conn.rollback()
            starts.append(cursor)
    assert first == k_ids[:4]
    assert starts == [(0, k_ids[3]), (1, 0), (1, k_ids[3] + 1), None]  # e-mail jobs sit one id after the key jobs


def test_relink_waits_in_id_order(conn, scopes):
    """An uncommitted matching job below a committed one: the relink waits on it holding no lock on the other."""
    pub = _test_connection(autocommit=False)
    rel = _test_connection(autocommit=True)
    try:
        insert_uncommitted = pub.cursor()
        insert_uncommitted.execute(
            "INSERT INTO job (type, source, agent_view_id, priority, reference_id, idempotency_key, status, attempt,"
            " max_attempts, requester_key, requester_trust) VALUES ('todo', 'jira', %s, 50, 'U', 'u', 'SUCCESS', 1, 3,"
            " 'jira:k', 'account')", (scopes["av1"],))
        low = insert_uncommitted.lastrowid
        bulk_jobs(conn, 1, key="jira:k", view=scopes["av1"], tag="high")
        locks: list[int] = []

        def relink():
            with identity.identity_lock(rel), identity.read_committed(rel):
                rel.begin()
                with rel.cursor() as cur:
                    identity.relink(cur, keys=("jira:k",))
                    locks.extend(_record_locks(cur))
                rel.commit()

        t, errors = _thread("R", relink)
        assert wait_until(lambda: _lock_waits(rel, pub) == 1, timeout=10)
        with conn.cursor() as cur:
            cur.execute("SELECT LOCK_DATA FROM performance_schema.data_locks d JOIN performance_schema.threads t"
                        " ON t.THREAD_ID = d.THREAD_ID WHERE t.PROCESSLIST_ID = %s AND d.OBJECT_NAME = 'job'"
                        " AND d.LOCK_TYPE = 'RECORD' AND d.LOCK_STATUS = 'GRANTED'", (rel.thread_id(),))
            # The wait converts the publish's implicit lock on `low` to an explicit one, listed under the
            # waiting thread, and the relink holds `low`'s key-index entry; it holds nothing on a higher row.
            held = {r["LOCK_DATA"] for r in cur.fetchall()} - {str(low), f"'jira:k', {low}"}
        pub.commit()
        t.join(30)
        assert not errors
    finally:
        pub.close()
        rel.close()
    assert held == set()
    assert locks == sorted(locks) and low in locks and len(locks) == 2


def test_parse_id_takes_ascii_digits_in_range():
    assert [identity.parse_id(v) for v in ("12", "²", "٣", "", "-1", "4294967295", "4294967296")] == [
        12, None, None, None, None, 4294967295, None]


def test_nameless_keys_are_never_offered_or_mapped(conn, scopes):
    a = user(conn, "a@example.com")
    insert(conn, requester("bitbucket:account:None"), scopes["av1"])
    assert identity.requester_options(conn, "", actor=None) == []
    for key in ("bitbucket:account:None", "jira:"):
        with pytest.raises(AccessError) as err:
            identity.map_identity(conn, a, key, actor=None)
        assert err.value.code == "REQUESTER_KEY_INVALID"


def test_relink_interleaved_values(conn, scopes, monkeypatch):
    """Keys, e-mails and a linked user with interleaved ids, over many small batches: each job once, right."""
    monkeypatch.setattr(identity, "RELINK_BATCH", 2)
    a, b = user(conn, "a@example.com"), user(conn, "b@example.com")
    for i in range(7):
        bulk_jobs(conn, 1, key="jira:k", view=scopes["av1"], tag=f"k{i}")
        bulk_jobs(conn, 1, key="jira:x", email="b@example.com", view=scopes["av1"], tag=f"e{i}")
        bulk_jobs(conn, 1, key="jira:gone", view=scopes["av1"], link=a, tag=f"l{i}")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (a,))
    counts, last = run_relink(conn, keys=("jira:k",), emails=("b@example.com",), linked_to=a)
    assert last is None
    assert counts == {"jira": {"linked": 14, "unlinked": 7, "unchanged": 0}}
    assert links() == [a, b, None] * 7


@pytest.mark.parametrize("dry_run", [False, True])
def test_job_of_several_values_counts_once(conn, scopes, dry_run):
    a = user(conn, "a@example.com")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (a,))
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av1"], link=a, tag="all")
    bulk_jobs(conn, 1, key="jira:k", email="a@example.com", view=scopes["av1"], tag="new")
    counts, _ = run_relink(conn, keys=("jira:k",), emails=("a@example.com",), linked_to=a, dry_run=dry_run)
    assert counts == {"jira": {"linked": 1, "unlinked": 0, "unchanged": 1}}


@DB_STRESS
def test_publish_and_map_at_scale(conn, scopes):
    a = user(conn, "a@example.com")
    b = user(conn, "b@example.com")
    stop = threading.Event()

    def publisher(i):
        c = _test_connection(autocommit=True)
        try:
            for _ in range(3):
                insert(c, requester("jira:k", "b@example.com"), scopes["av1"])
        finally:
            c.close()

    def flipper():
        c = _test_connection(autocommit=True)
        try:
            while not stop.is_set():
                identity.map_identity(c, a, "jira:k", actor=ADMIN)
                identity.unmap_identity(c, a, mapping_id(c, "jira:k"), actor=ADMIN)
            identity.map_identity(c, a, "jira:k", actor=ADMIN)
        finally:
            c.close()

    errors: list[BaseException] = []
    with ThreadPoolExecutor(CONCURRENT_WORKERS_STRESS_TEST + 1) as pool:
        flip = pool.submit(flipper)
        try:
            for f in [pool.submit(publisher, i) for i in range(CONCURRENT_WORKERS_STRESS_TEST)]:
                if f.exception(120) is not None:
                    errors.append(f.exception())
        finally:
            stop.set()  # else a failed publisher leaves the flipper running and the pool never closes
        if flip.exception(120) is not None:
            errors.append(flip.exception())
    assert not errors, errors  # the error, with its MySQL code
    assert set(links()) == {a} and len(links()) == 3 * CONCURRENT_WORKERS_STRESS_TEST
    assert b != a


def test_t2_failure_keeps_committed_counts(conn, scopes, monkeypatch):
    monkeypatch.setattr(identity, "RELINK_BATCH", 2)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 5, key="jira:k", view=scopes["av1"])
    real, calls = identity._relink, []

    def second_fails(cur, **kwargs):
        calls.append(kwargs["start"])
        if len(calls) == 2:
            raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")
        return real(cur, **kwargs)

    monkeypatch.setattr(identity, "_relink", second_fails)
    _, linked, _ = identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    monkeypatch.setattr(identity, "_relink", real)
    assert linked == 2  # the first batch committed
    [row] = queued()
    assert (row["value_no"], row["last_job_id"]) == calls[1]
    with conn.cursor() as cur:
        cur.execute("UPDATE identity_relink SET next_try_at = NOW()")
    identity.relink_pending(conn)
    assert queued() == [] and links() == [a] * 5


def test_unmap_and_publish_lookup_do_not_deadlock(conn, scopes, monkeypatch):
    """Unmap locks the mapping by its unique key first, the order a publish's lookup takes (SCL-1)."""
    a = user(conn, "a@example.com")
    identity.map_identity(conn, a, "jira:k", actor=ADMIN)
    ident = mapping_id(conn, "jira:k")
    reached, release = threading.Event(), threading.Event()
    real = pymysql.cursors.Cursor.execute

    def paused(self, query, args=None):  # stop unmap just before its DELETE, holding its locks
        if threading.current_thread().name == "U" and query.startswith("DELETE FROM user_identity"):
            reached.set()
            assert release.wait(30)
        return real(self, query, args)

    monkeypatch.setattr(pymysql.cursors.Cursor, "execute", paused)
    u_conn, p_conn = _test_connection(autocommit=True), _test_connection(autocommit=True)
    try:
        unmap, u_errors = _thread("U", lambda: identity.unmap_identity(u_conn, a, ident, actor=ADMIN))
        assert reached.wait(10)

        def lookup():
            p_conn.begin()
            with p_conn.cursor() as cur:
                identity._mapped_user_ids(cur, ["jira:k"], lock=True)
            p_conn.commit()

        publish, p_errors = _thread("P", lookup)
        assert wait_until(lambda: _lock_waits(u_conn, p_conn) > 0)
        release.set()
        unmap.join(30)
        publish.join(30)
    finally:
        release.set()
        u_conn.close()
        p_conn.close()
    assert not u_errors and not p_errors, (u_errors, p_errors)


def test_pending_advances_past_keys_with_no_jobs(conn, monkeypatch):
    monkeypatch.setattr(identity, "RELINK_READS", 5)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO identity_relink (`keys`, emails, next_try_at) VALUES (%s, '[]', NOW())",
                    (json.dumps([f"jira:empty{i}" for i in range(12)]),))
    conn.commit()
    identity.relink_pending(conn, budget=1)
    assert [(r["value_no"], r["last_job_id"]) for r in queued()] == [(5, 0)]
    identity.relink_pending(conn, budget=2)
    assert queued() == []


def test_email_relink_leaves_a_near_match(conn, scopes):
    """The job column's collation finds "ïa" for "ia"; the relink compares exactly, so a job of another address
    is not read, and not unlinked while the flag is off (PLN-3)."""
    other = user(conn, "other@example.com")
    identity.map_identity(conn, other, "jira:near", actor=ADMIN)
    near = insert(conn, requester("jira:near", "ïa@example.com"), scopes["av1"])
    assert link_of(near) == other
    set_flag(conn, False)
    counts, _ = run_relink(conn, emails=["ia@example.com"])
    assert link_of(near) == other and not counts.get("unlinked")


def test_sweep_batch_examines_one_window(conn, scopes, monkeypatch):
    """A --days sweep over a long, quiet history: each batch reads at most RELINK_SCAN ids, and the cursor walks
    the empty windows to the one recent match (CODE-8)."""
    monkeypatch.setattr(identity, "RELINK_SCAN", 10)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 35, key="jira:old", view=scopes["av1"], tag="old")
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET created_at = NOW() - INTERVAL 30 DAY WHERE requester_key = 'jira:old'")
    bulk_jobs(conn, 1, key="jira:new", email="a@example.com", view=scopes["av1"], tag="new")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT MIN(id) AS lo, (SELECT MAX(id) FROM job) AS top FROM job WHERE requester_key = 'jira:old'")
        lo, top = cur.fetchone().values()
    scanned, starts = [], []
    real = identity._candidates

    def spy(cur, value, **kw):
        scanned.append((kw["after"], kw["upto"]))
        return real(cur, value, **kw)

    monkeypatch.setattr(identity, "_candidates", spy)
    since = datetime.datetime.now() - datetime.timedelta(days=1)
    with identity.identity_lock(conn), identity.read_committed(conn):
        cursor = (0, lo - 1)
        while cursor is not None:
            conn.begin()
            with conn.cursor() as cur:
                _, cursor = identity.relink(cur, since=since, until=top, start=cursor)
            conn.commit()
            starts.append(cursor)
    windows = -(-(top - lo + 1) // 10)  # ids may have gaps: a bulk insert reserves auto-increment ranges
    assert 4 <= len(scanned) == len(starts) <= windows and starts[-1] is None  # a gap is skipped, not walked
    assert all(upto - after <= 10 for after, upto in scanned) and scanned[-1][1] == top  # ends at the start's top
    assert links("requester_key = 'jira:new'") == [a]


def _examined(cur) -> int:
    cur.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
    return sum(int(r["Value"]) for r in cur.fetchall())


@pytest.mark.parametrize("case", ["email_owned_by_key", "linked_owned_by_key", "sweep_old_jobs"])
def test_relink_batch_examines_a_bounded_number_of_rows(conn, scopes, monkeypatch, case):
    """Every batch examines at most about RELINK_BATCH rows (RELINK_SCAN for a sweep), also when every row it
    reads is excluded or older than the sweep's date, and the cursor still moves (CODE-8)."""
    monkeypatch.setattr(identity, "RELINK_BATCH", 3)
    monkeypatch.setattr(identity, "RELINK_SCAN", 3)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 12, key="jira:k", email="a@example.com", view=scopes["av1"], link=a, tag="h")
    with conn.cursor() as cur:
        cur.execute("SELECT MIN(id) AS lo FROM job WHERE requester_key = 'jira:k'")
        lo = cur.fetchone()["lo"]
    conn.commit()
    filters = {"email_owned_by_key": {"keys": ["jira:k"], "emails": ["a@example.com"]},
               "linked_owned_by_key": {"keys": ["jira:k"], "linked_to": a},
               "sweep_old_jobs": {"since": datetime.datetime.now() + datetime.timedelta(days=1),
                                  "until": lo + 11}}[case]
    start = (0, lo - 1) if case == "sweep_old_jobs" else (0, 0)
    if case in ("email_owned_by_key", "linked_owned_by_key"):
        start = (1, 0)  # past the key: every row the next value reads is the key's
    examined, batches = [], 0
    with identity.identity_lock(conn), identity.read_committed(conn):
        cursor = start
        while cursor is not None:
            batches += 1
            assert batches < 50
            conn.begin()
            with conn.cursor() as cur:
                before = _examined(cur)
                _, cursor = identity.relink(cur, **filters, start=cursor)
                examined.append(_examined(cur) - before)
            conn.rollback()
    assert batches >= 4  # 12 rows, 3 a batch: the cursor walked them
    assert max(examined) <= 3 + 8, examined  # the batch, plus the few point reads of the batch's own queries


def test_backfill_after_enabling_links_an_in_flight_publish(conn, scopes, monkeypatch):
    """A publish that read the flag as off, and commits after the operator turned it on, is linked by the one
    `--days` backfill the operator runs, also when it is the only job past the last committed one and an id
    gap away from it (PLN-3)."""
    monkeypatch.setattr(identity, "RELINK_SCAN", 10)
    a = user(conn, "a@example.com")
    bulk_jobs(conn, 1, key="jira:other", view=scopes["av1"], tag="last")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, 'jira:k')", (a,))
        cur.execute("SELECT MAX(id) AS top FROM job")
        gap = cur.fetchone()["top"] + 100  # a burned id: the next job is 100 ids past the last committed one
        cur.execute("INSERT INTO job (id, type, source, priority, reference_id, idempotency_key, status, attempt,"
                    " max_attempts) VALUES (%s, 'todo', 'jira', 50, 'GAP', 'gap', 'SUCCESS', 1, 3)", (gap,))
        cur.execute("DELETE FROM job WHERE id = %s", (gap,))
    conn.commit()
    set_flag(conn, False)
    reached, release = threading.Event(), threading.Event()
    real = identity.link_enabled

    def paused(*args, **kwargs):
        value = real(*args, **kwargs)
        if threading.current_thread().name == "A":
            reached.set()
            assert release.wait(30)
        return value

    monkeypatch.setattr(identity, "link_enabled", paused)
    pub, rep = _test_connection(autocommit=True), _test_connection(autocommit=True)
    try:
        publish, perr = _thread("A", lambda: insert(pub, requester("jira:k"), scopes["av1"]))
        assert reached.wait(10)  # the publish read the flag (off) and stops before it commits
        set_flag(conn, True)
        since = datetime.datetime.now() - datetime.timedelta(days=1)
        backfill, berr = _thread("B", lambda: run_relink(rep, since=since))
        assert wait_until(lambda: _lock_waits(rep, pub) > 0 or not backfill.is_alive(), timeout=60)
        release.set()
        publish.join(30), backfill.join(30)
        assert not perr and not berr
    finally:
        pub.close(), rep.close()
    assert links("requester_key = 'jira:k'") == [a]


@pytest.mark.parametrize("near", ["ïa@example.com", "IA@example.com", "ia@example.com "])
def test_repair_does_not_wait_on_a_near_match(conn, scopes, near):
    """A relink of `ia@example.com` never waits on a job of a near match: an accent, a case or a trailing space
    (PLN-3, SEC-7)."""
    user(conn, "ia@example.com")
    bulk_jobs(conn, 1, key="jira:n", email=near, view=scopes["av1"], tag="near")
    worker = _test_connection(autocommit=False)
    try:
        with worker.cursor() as cur:
            cur.execute("UPDATE job SET priority = 51 WHERE requester_key = 'jira:n'")
        with conn.cursor() as cur:
            cur.execute("SET SESSION innodb_lock_wait_timeout = 2")
        run_relink(conn, emails=["ia@example.com"])
    finally:
        worker.rollback()
        worker.close()
        with conn.cursor() as cur:
            cur.execute("SET SESSION innodb_lock_wait_timeout = DEFAULT")


def test_sweep_ends_at_the_jobs_it_started_with(conn, scopes, monkeypatch):
    """Jobs published while a `--days` sweep runs are past its end: it finishes, at the last job it started with
    (PLN-3)."""
    monkeypatch.setattr(identity, "RELINK_SCAN", 3)
    bulk_jobs(conn, 4, key="jira:s", view=scopes["av1"], tag="s")
    conn.commit()
    since = datetime.datetime.now() - datetime.timedelta(days=1)
    batches = 0

    def publish_more(cur):
        nonlocal batches
        batches += 1
        assert batches < 20
        other = _test_connection(autocommit=True)
        try:
            bulk_jobs(other, 3, key="jira:t", view=scopes["av1"], tag=f"t{batches}")
        finally:
            other.close()
        return cur

    _, cursor = run_relink(conn, cur_wrap=publish_more, since=since)
    assert cursor is None and batches <= 3  # 4 jobs, 3 ids a window: without the end it never stops


def test_requester_options_offer_only_a_key_saved_as_shown(conn, scopes):
    """A stored key that `valid_key` would change ("jira:k " → "jira:k") is not offered: picking it would map
    another requester (SEC-7)."""
    bulk_jobs(conn, 1, key="jira:k", view=scopes["av1"], tag="plain")
    bulk_jobs(conn, 1, key="jira:k ", view=scopes["av1"], tag="padded")
    bulk_jobs(conn, 1, key=" jira:k", view=scopes["av1"], tag="lead")
    conn.commit()
    assert [o["requester_key"] for o in identity.requester_options(conn, "jira", actor=ADMIN)] == ["jira:k"]


def test_requester_options_refused_keys_do_not_fill_the_page(conn, scopes):
    """Newer keys the admin may not pick never push an older valid key off a one-row page (PLN-3)."""
    bulk_jobs(conn, 1, key="jira:k", view=scopes["av1"], tag="old")
    bulk_jobs(conn, 1, key="jira:k ", view=scopes["av1"], tag="new")
    bulk_jobs(conn, 1, key="jira:k\t", view=scopes["av1"], tag="tab")
    conn.commit()
    assert [o["requester_key"] for o in identity.requester_options(conn, "jira:k", actor=ADMIN, limit=1)] == ["jira:k"]


@pytest.mark.parametrize(("refused", "kept"), [
    ("", None),                         # empty: `valid_key` refuses it
    ("jira:k\x85", None),               # NEL at the end: `strip` removes it
    ("jira:k\x01", None),               # a control character
    ("jira:a\x85b", "jira:a\x85b"),     # NEL inside: not a control character for `valid_key`
])
def test_requester_options_filter_matches_valid_key(conn, scopes, refused, kept):
    """The SQL filter before LIMIT agrees with `valid_key`: what it refuses never takes the one row, what it
    keeps is offered (PLN-3)."""
    bulk_jobs(conn, 1, key="jira:z", view=scopes["av1"], tag="old")
    bulk_jobs(conn, 1, key=refused, view=scopes["av1"], tag="new")
    conn.commit()
    got = [o["requester_key"] for o in identity.requester_options(conn, "", actor=ADMIN, limit=1)]
    assert got == [kept or "jira:z"]
