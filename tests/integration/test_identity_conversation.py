"""A linked requester reads their channel conversations (conversation/src/service.py `_may_read`, `_list_mine`).

Every access test seeds an ownerless channel conversation on the job's thread first: the gate reads that
row, so without it a denial would prove nothing.
"""
# ruff: noqa: F811
from __future__ import annotations

import uuid

import pymysql
import pytest

from agento.framework.access import account_flows, accounts, identity
from agento.framework.channels import registry
from agento.framework.channels.base import PromptFragments
from agento.framework.job_models import RequesterTrust
from agento.framework.threads import ensure_thread
from agento.modules.conversation.src import routes, service
from tests.waiting import wait_until

from .access_fixtures import conn  # noqa: F401 (fixture)
from .conftest import _test_connection
from .identity_fixtures import insert, link_of, requester, set_flag, user
from .test_conversation_submission import _Req
from .test_identity import _lock_waits, _pause_in, _thread

PLAIN, SEAM, GONE = "plainch", "seamch", "gonech"


class _Channel:
    """A channel with no `conversation_access` member: its read is "no opinion", so a link may grant it."""

    def __init__(self, name: str) -> None:
        self.name = name

    def get_prompt_fragments(self, reference_id, config=None):
        return PromptFragments(read_context="r", respond="r")

    def get_followup_fragments(self, reference_id, instructions, config=None):
        return PromptFragments(read_context="r", respond="r")


class _Seam(_Channel):
    """A channel that decides read alone."""

    def __init__(self) -> None:
        super().__init__(SEAM)
        self.answer: bool | None = None
        self.boom = False
        self.shared: list[int] = []

    def conversation_access(self, conn, user, conversation, mode):
        if self.boom:
            raise RuntimeError("down")
        return self.answer

    def shared_thread_ids(self, conn, user, *, before, limit):
        return sorted((i for i in self.shared if before is None or i < before), reverse=True)[:limit]


@pytest.fixture(autouse=True)
def active_scopes(conn):
    """`agent_view` and `workspace` outlive a test (conftest wipes neither): undo a deactivation."""
    yield
    with conn.cursor() as cur:
        cur.execute("UPDATE agent_view SET is_active = 1")
        cur.execute("UPDATE workspace SET is_active = 1")


@pytest.fixture(autouse=True)
def channels(monkeypatch, conn):
    set_flag(conn, True)
    seam = _Seam()
    monkeypatch.setitem(registry._CHANNELS, PLAIN, _Channel(PLAIN))
    monkeypatch.setitem(registry._CHANNELS, SEAM, seam)
    return seam


def _thread_conv(conn, world, *, view="view", channel=PLAIN, owner=None) -> tuple[int, str]:
    """An active channel conversation (ownerless unless `owner`) and its thread ref."""
    ref = str(uuid.uuid4())
    with conn.cursor() as cur:
        thread_id = ensure_thread(cur, agent_view_id=world[view], ref=f"{channel}:{ref}")
        cid = service.ensure_channel_conversation(
            cur, thread_id=thread_id, agent_view_id=world[view], channel=channel, external_ref=ref,
            user_id=owner, title="t")
    conn.commit()
    return cid, f"{channel}:{ref}"


def _linked(conn, world, key="jira:ann", email="ann@example.com", **kw) -> tuple[int, int]:
    """A conversation whose only job is asked by `key` / `email`: (conversation id, job id)."""
    view = kw.pop("view", "view")
    cid, thread = _thread_conv(conn, world, view=view, **kw)
    return cid, insert(conn, requester(key, email), world[view], thread=thread)


def _me(conn, uid) -> accounts.User:
    """The user as a fresh sign-in loads it."""
    found = accounts.get_user(conn, uid)
    assert found is not None
    return found


def _mine(conn, uid) -> list[int]:
    return [c["id"] for c in routes.index(_Req(conn, _me(conn, uid), query={"scope": "mine"})).body]


def _shows(conn, uid, cid) -> int:
    return routes.show(_Req(conn, _me(conn, uid), params={"id": str(cid)})).status


def _reads(conn, uid, cid) -> bool:
    listed, status = cid in _mine(conn, uid), _shows(conn, uid, cid)
    assert listed == (status == 200), (listed, status)  # the list and show agree (one gate)
    return listed


@pytest.fixture
def ann(conn, world):
    return user(conn, "ann@example.com")


def test_linked_conversation_in_mine(conn, world, ann):
    cid, job = _linked(conn, world)
    assert link_of(job) == ann
    assert _reads(conn, ann, cid)
    assert not _reads(conn, world["stranger"].id, cid)


def test_linked_without_reach_is_hidden(conn, world, ann):
    cid, _ = _linked(conn, world, view="other_view")
    assert not _reads(conn, ann, cid)


def test_linked_null_view_is_hidden(conn, world, ann):
    cid, _ = _linked(conn, world)
    with conn.cursor() as cur:  # what the view delete's ON DELETE SET NULL leaves
        cur.execute("UPDATE conversation SET agent_view_id = NULL WHERE id = %s", (cid,))
    assert not _reads(conn, ann, cid)


def test_linked_row_is_not_owned(conn, world, ann):
    cid, _ = _linked(conn, world)
    [row] = [c for c in routes.index(_Req(conn, _me(conn, ann), query={"scope": "mine"})).body if c["id"] == cid]
    assert row["owned"] is False
    shown = routes.show(_Req(conn, _me(conn, ann), params={"id": str(cid)})).body
    assert shown["owned"] is False
    renamed = routes.update(_Req(conn, _me(conn, ann), params={"id": str(cid)}, json={"title": "mine now"}))
    assert renamed.status == 403


def test_linked_reader_may_unblock_but_not_post(conn, world, ann):
    cid, job = _linked(conn, world)
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET status = 'PAUSED', session_id = NULL WHERE id = %s", (job,))
        cur.execute("INSERT INTO message (conversation_id, role, content, job_id, job_state) "
                    "VALUES (%s, 'user', 'q', %s, 'published')", (cid, job))
        message_id = cur.lastrowid
    me = _me(conn, ann)
    freed = routes.unblock(_Req(conn, me, params={"id": cid, "message_id": message_id}))
    assert freed.status == 200
    posted = routes.send(_Req(conn, me, params={"id": str(cid)}, json={"client_message_id": "m1", "content": "hi"}))
    assert posted.status == 403


def test_user_key_link_grants_no_read(conn, world, ann):
    """A former schedule owner: their `user:<id>` jobs link to them, and grant no read."""
    cid, thread = _thread_conv(conn, world)
    job = insert(conn, requester(f"user:{ann}", trust=RequesterTrust.ACCOUNT), world["view"], thread=thread)
    assert link_of(job) == ann
    assert not _reads(conn, ann, cid)


def test_flag_off_removes_read(conn, world, ann):
    cid, _ = _linked(conn, world)
    set_flag(conn, False)
    assert not _reads(conn, ann, cid)


def test_linked_row_never_pinned(conn, world, ann):
    cid, _ = _linked(conn, world, owner=world["owner"].id)
    own = service.create_conversation(conn, user_id=ann, agent_view_id=world["view"], title="own")
    with conn.cursor() as cur:  # the owner pinned it long ago; ann's own thread is newer
        cur.execute("UPDATE conversation SET pinned_at = NOW(), updated_at = '2020-01-01' WHERE id = %s", (cid,))
    rows = routes.index(_Req(conn, _me(conn, ann), query={"scope": "mine"})).body
    assert [r["id"] for r in rows] == [own, cid]
    assert rows[1]["pinned"] is False
    owner_rows = routes.index(_Req(conn, world["owner"], query={"scope": "mine"})).body
    assert [r["pinned"] for r in owner_rows if r["id"] == cid] == [True]


def _deny(conn, world, how, cids, jobs):
    with conn.cursor() as cur:
        if how == "flag_off":
            set_flag(conn, False)
        elif how == "view_inactive":
            cur.execute("UPDATE agent_view SET is_active = 0 WHERE id = %s", (world["view"],))
        elif how == "workspace_inactive":
            cur.execute("UPDATE workspace SET is_active = 0 WHERE id = %s", (world["workspace"],))
        elif how == "stale_link":  # the link is stored, but no mapping or email makes it current
            cur.execute(f"UPDATE job SET requester_email = 'x@example.com' WHERE id IN ({','.join(['%s'] * len(jobs))})",
                        jobs)


@pytest.mark.parametrize("how", ["flag_off", "view_inactive", "workspace_inactive", "no_reach", "channel_disabled",
                                 "stale_link"])
def test_denied_linked_rows_do_not_fill_the_page(conn, world, ann, how):
    own = service.create_conversation(conn, user_id=ann, agent_view_id=world["view"], title="own")
    with conn.cursor() as cur:  # an owner reads a thread whose view is gone, whatever its scope says
        cur.execute("UPDATE conversation SET agent_view_id = NULL, updated_at = '2020-01-01' WHERE id = %s", (own,))
    view = "other_view" if how == "no_reach" else "view"
    channel = GONE if how == "channel_disabled" else PLAIN
    made = [_linked(conn, world, view=view, channel=channel) for _ in range(service.MAX_PINNED + 2)]
    _deny(conn, world, how, [c for c, _ in made], [j for _, j in made])
    assert [r["id"] for r in service.list_visible(conn, user=_me(conn, ann), limit=1)] == [own]


def test_seam_channel_ignores_links(conn, world, ann, channels):
    cid, _ = _linked(conn, world, channel=SEAM)
    channels.shared = [cid]
    me = _me(conn, ann)
    assert cid not in _mine(conn, ann)
    shared = routes.index(_Req(conn, me, query={"scope": "shared"})).body["conversations"]
    assert cid not in [c["id"] for c in shared]
    assert _shows(conn, ann, cid) == 404


@pytest.mark.parametrize("refusal", ["answers_false", "disabled", "raises"])
def test_channel_refusal_wins_over_link(conn, world, ann, channels, refusal, monkeypatch):
    cid, _ = _linked(conn, world, channel=SEAM)
    channels.answer = False
    if refusal == "disabled":
        monkeypatch.delitem(registry._CHANNELS, SEAM)
    channels.boom = refusal == "raises"
    assert not _reads(conn, ann, cid)


def _views(conn, world, n) -> list[int]:
    ids = []
    with conn.cursor() as cur:
        for i in range(n):
            cur.execute("INSERT IGNORE INTO agent_view (workspace_id, code, label) VALUES (%s, %s, %s)",
                        (world["workspace"], f"bound-{i}", f"bound-{i}"))
            cur.execute("SELECT id FROM agent_view WHERE code = %s", (f"bound-{i}",))
            ids.append(cur.fetchone()["id"])
    accounts.add_grant(conn, "user", "operation", "artifact.launch", workspace_id=world["workspace"])
    return ids


def test_mine_query_bound(conn, world, ann, selects, monkeypatch):
    views = _views(conn, world, 30)
    flags: list = []
    real = identity.link_enabled
    monkeypatch.setattr(identity, "link_enabled", lambda c, v: (flags.append(v), real(c, v))[1])
    selects.clear()
    assert service.list_visible(conn, user=_me(conn, ann), limit=10) == []
    assert (len([s for s in selects if "FROM conversation" in s]), flags) == (2, [])

    for view in views[:2]:
        for _ in range(3):
            _cid, thread = _thread_conv(conn, {**world, "v": view}, view="v")
            insert(conn, requester("jira:ann", "ann@example.com"), view, thread=thread)
    flags.clear()
    assert len(service.list_visible(conn, user=_me(conn, ann), limit=10)) == 6
    assert sorted(flags) == sorted(views[:2])


def test_shared_list_runs_no_per_row_link_lookup(conn, world, ann, channels, selects):
    made = [_linked(conn, world, channel=SEAM) for _ in range(10)]
    with conn.cursor() as cur:
        cur.execute(f"SELECT thread_id FROM conversation WHERE id IN ({','.join(['%s'] * 10)})", [c for c, _ in made])
        channels.shared = [r["thread_id"] for r in cur.fetchall()]
    selects.clear()
    service.list_shared(conn, user=_me(conn, ann), limit=20, before=None)
    assert [s for s in selects if "FROM job j WHERE j.thread_id" in s] == []


def test_stale_link_grants_nothing(conn, world, ann, monkeypatch):
    bob = user(conn, "bob@example.com")
    identity.map_identity(conn, ann, "jira:k", actor=None)
    cid, job = _linked(conn, world, key="jira:k", email=None)
    assert link_of(job) == ann
    with monkeypatch.context() as mp:  # T2 never runs: the stored link is now stale
        mp.setattr(identity, "_second", lambda *a, **k: None)
        identity.unmap_identity(conn, ann, _mapping(conn, "jira:k"), actor=None)
        identity.map_identity(conn, bob, "jira:k", actor=None)
    assert link_of(job) == ann
    assert (_reads(conn, ann, cid), _reads(conn, bob, cid)) == (False, False)
    with conn.cursor() as cur:  # the cron repair's first try is due now, not in a minute
        cur.execute("UPDATE identity_relink SET next_try_at = NOW()")
    identity.relink_pending(conn)
    assert link_of(job) == bob
    assert (_reads(conn, ann, cid), _reads(conn, bob, cid)) == (False, True)


def _mapping(conn, key) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM user_identity WHERE requester_key = %s", (key,))
        return cur.fetchone()["id"]


def test_unmap_revokes_read_at_t1(conn, world, ann, monkeypatch):
    identity.map_identity(conn, ann, "jira:k", actor=None)
    cid, _ = _linked(conn, world, key="jira:k", email=None)
    assert _reads(conn, ann, cid)
    reached, release = _pause_in(monkeypatch, "_second", "B")
    other = _test_connection(autocommit=True)
    try:
        unmap, errors = _thread("B", lambda: identity.unmap_identity(other, ann, _mapping(conn, "jira:k"), actor=None))
        assert reached.wait(10)
        assert not _reads(conn, ann, cid)  # T1 committed, T2 still pending
        release.set()
        unmap.join(30)
        assert not errors
    finally:
        other.close()
    assert not _reads(conn, ann, cid)


@pytest.mark.parametrize("kind", ["unmap", "rename"])
def test_t2_failure_revokes_read(conn, world, ann, kind, monkeypatch):
    if kind == "unmap":
        identity.map_identity(conn, ann, "jira:k", actor=None)
        cid, _ = _linked(conn, world, key="jira:k", email=None)
    else:
        cid, _ = _linked(conn, world)
    assert _reads(conn, ann, cid)

    def failing(*args, **kwargs):
        raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")

    monkeypatch.setattr(identity, "_relink", failing)
    if kind == "unmap":
        identity.unmap_identity(conn, ann, _mapping(conn, "jira:k"), actor=None)
    else:
        account_flows.rename_user(conn, "ann@example.com", "ann.new@example.com")
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM identity_relink")
        assert cur.fetchone()["n"] == 1  # the queued repair stays
    assert not _reads(conn, ann, cid)


def test_publish_race_grants_mapped_user(conn, world, monkeypatch):
    """A's job decides its email link, M's mapping commits before A does: until M's T2, nobody reads."""
    email_user = user(conn, "e@example.com")
    m = user(conn, "m@example.com")
    cid, thread = _thread_conv(conn, world)
    reached_a, release_a = _pause_in(monkeypatch, "decide", "A", when=lambda *a, **k: k.get("mapped_user_id") is None)
    reached_b, release_b = _pause_in(monkeypatch, "_second", "B")
    pub, mapper = _test_connection(autocommit=True), _test_connection(autocommit=True)
    jobs: list[int] = []
    try:
        with pub.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
        publish, perr = _thread("A", lambda: jobs.append(
            insert(pub, requester("jira:k", "e@example.com"), world["view"], thread=thread)))
        assert reached_a.wait(10)
        mapping, merr = _thread("B", lambda: identity.map_identity(mapper, m, "jira:k", actor=None))
        assert wait_until(lambda: reached_b.is_set() or _lock_waits(pub, mapper) > 0)
        release_a.set()
        publish.join(30)
        assert reached_b.wait(10) and not perr
        assert link_of(jobs[0]) == email_user
        assert (_reads(conn, email_user, cid), _reads(conn, m, cid)) == (False, False)
        release_b.set()
        mapping.join(30)
        assert not merr
    finally:
        release_a.set(), release_b.set()
        pub.close(), mapper.close()
    assert (_reads(conn, email_user, cid), _reads(conn, m, cid)) == (False, True)


def _run_of(conn, cid, job) -> None:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO execution (execution_id, job_id, attempt, status, conversation_id) "
                    "VALUES (%s, %s, 1, 'succeeded', %s)", (str(uuid.uuid4()), job, cid))


def test_run_carries_requester_username(conn, world, ann):
    cid, job = _linked(conn, world)
    _run_of(conn, cid, job)
    [run] = routes.show(_Req(conn, _me(conn, ann), params={"id": str(cid)})).body["runs"]
    assert run["requester"] == "ann@example.com"


def test_unlinked_run_shows_display_name(conn, world):
    cid, thread = _thread_conv(conn, world)
    job = insert(conn, requester("jira:x", None, display_name="Xavier Q."), world["view"], thread=thread)
    _run_of(conn, cid, job)
    [run] = routes.show(_Req(conn, world["admin"], params={"id": str(cid)})).body["runs"]
    assert run["requester"] == "Xavier Q."


def test_message_carries_author_username(conn, world, ann):
    cid, _ = _linked(conn, world)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO message (conversation_id, role, author_user_id, content) VALUES (%s, 'user', %s, 'q')",
                    (cid, ann))
    [message] = routes.messages(_Req(conn, _me(conn, ann), params={"id": str(cid)})).body
    assert message["author"] == "ann@example.com"


def _force_link(conn, job, uid) -> None:
    """A stale `requester_user_id` (an old relink, a repair still pending): the gate must not trust it."""
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET requester_user_id = %s WHERE id = %s", (uid, job))
    conn.commit()


def test_near_identifier_with_stale_link_is_not_read(conn, world):
    abc, ia = user(conn, "abc@example.com"), user(conn, "ia@example.com")
    identity.map_identity(conn, abc, "jira:abc", actor=None)
    for uid, key, email in ((abc, "jira:Abc", None), (abc, "jira:äbc", None), (ia, "jira:other", "ïa@example.com")):
        cid, job = _linked(conn, world, key=key, email=email)
        _force_link(conn, job, uid)
        assert not _reads(conn, uid, cid)


def test_plain_login_name_never_takes_the_email_branch(conn, world):
    legacy = user(conn, "legacy")
    cid, job = _linked(conn, world, key="jira:legacy", email="legacy")
    assert link_of(job) is None
    _force_link(conn, job, legacy)
    assert not _reads(conn, legacy, cid)
    assert identity.decide("jira:legacy", "legacy", RequesterTrust.ACCOUNT, link_on=True, panel_user_id=None,
                           mapped_user_id=None, email_user_id=legacy) is None


def test_stale_link_does_not_name_the_renamed_user(conn, world, ann, monkeypatch):
    cid, job = _linked(conn, world)
    _run_of(conn, cid, job)

    def failing(*args, **kwargs):
        raise pymysql.err.OperationalError(1205, "Lock wait timeout exceeded")

    monkeypatch.setattr(identity, "_relink", failing)
    account_flows.rename_user(conn, "ann@example.com", "ann.new@example.com")
    assert link_of(job) == ann  # the repair is pending
    [run] = routes.show(_Req(conn, world["admin"], params={"id": str(cid)})).body["runs"]
    assert run["requester"] is None


def _label(conn, world, cid) -> str | None:
    [run] = routes.show(_Req(conn, world["admin"], params={"id": str(cid)})).body["runs"]
    return run["requester"]


def test_label_follows_the_flag(conn, world, ann):
    cid, job = _linked(conn, world)
    _run_of(conn, cid, job)
    assert _label(conn, world, cid) == "ann@example.com"
    set_flag(conn, False)
    assert link_of(job) == ann  # no relink ran: only the label's own check hides the name
    assert _label(conn, world, cid) is None


def test_label_of_a_plain_login_name(conn, world):
    legacy = user(conn, "legacy")
    cid, job = _linked(conn, world, key="jira:legacy", email="legacy")
    _force_link(conn, job, legacy)
    _run_of(conn, cid, job)
    assert _label(conn, world, cid) is None  # by e-mail, and "legacy" is no mailbox
    identity.map_identity(conn, legacy, "jira:legacy", actor=None)
    assert link_of(job) == legacy
    assert _label(conn, world, cid) == "legacy"  # by mapping


def test_linked_job_of_another_view_grants_nothing(conn, world, ann):
    """A sub-agent job of another view on the thread: its requester link does not open the conversation."""
    cid, _ = _thread_conv(conn, world)
    child = insert(conn, requester("jira:ann", "ann@example.com"), world["other_view"])
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET thread_id = (SELECT thread_id FROM conversation WHERE id = %s), depth = 1"
                    " WHERE id = %s", (cid, child))
    conn.commit()
    assert link_of(child) == ann
    assert not _reads(conn, ann, cid)


@pytest.mark.parametrize("kind", ["channel", "panel"])
def test_label_of_a_child_run_in_another_view(conn, world, ann, kind):
    """A reader of the parent conversation sees a sub-agent run of another view, never a user's name: neither a
    linked channel requester's nor a panel requester's (SEC-7)."""
    cid, _ = _thread_conv(conn, world)
    req = requester("jira:ann", "ann@example.com") if kind == "channel" else requester(f"user:{ann}")
    child = insert(conn, req, world["other_view"])
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET thread_id = (SELECT thread_id FROM conversation WHERE id = %s), depth = 1"
                    " WHERE id = %s", (cid, child))
    conn.commit()
    assert link_of(child) == ann
    _run_of(conn, cid, child)
    assert _label(conn, world, cid) is None


def test_mixed_case_user_key_is_a_channel_key(conn, world, ann):
    """ "User:42" is not the reserved panel prefix: it maps, shows in the picker, and its mapping opens the thread."""
    cid, job = _linked(conn, world, key="User:42", email=None)
    keys = [o["requester_key"] for o in identity.requester_options(conn, "", actor=None)]
    assert "User:42" in keys
    identity.map_identity(conn, ann, "User:42", actor=None)
    assert link_of(job) == ann
    assert _reads(conn, ann, cid)
