"""The panel API of channel mappings against a real MySQL (web/api.py, framework/access/identity.py)."""
# ruff: noqa: F811
from __future__ import annotations

import pytest

from agento.framework.access import accounts, sessions
from agento.web import api

from .access_fixtures import conn, scopes  # noqa: F401 (fixtures)
from .identity_fixtures import insert, link_of, requester, set_flag

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def flag_on(conn):
    set_flag(conn, True)


def request(conn, user: accounts.User, body=None, params=None, query=None) -> api.Request:
    session, _ = sessions.create_session(conn, user)
    return api.Request(method="POST", path="/", headers={}, body=b"", cookies={}, origins=None, conn=conn,
                       session=session, session_token="token", json=body, params=params or {}, query=query or {})


@pytest.fixture
def people(conn):
    accounts.create_role(conn, "support", "Support")
    accounts.set_role_grants(conn, "support", tools=[], operations=["admin.users", "admin.users.edit"])
    return {"root": accounts.create_user(conn, "root@example.com", "admin", PASSWORD),
            "sam": accounts.create_user(conn, "sam@example.com", "support", PASSWORD),
            "ann": accounts.create_user(conn, "ann@example.com", "user", PASSWORD),
            "bob": accounts.create_user(conn, "bob@example.com", "user", PASSWORD)}


def map_key(conn, people, who, key, as_="root"):
    return api.admin_map_identity(request(conn, people[as_], {"requester_key": key}, {"id": str(people[who].id)}))


def test_admin_maps_identity_and_gets_count(conn, scopes, people):
    job = insert(conn, requester("jira:k", display_name="Ann K."), scopes["av1"])
    first = map_key(conn, people, "ann", "jira:k")
    assert (first.status, first.body["linked"], first.body["identity"]["requester_key"]) == (201, 1, "jira:k")
    assert first.body["identity"]["created_at"].endswith("Z")
    assert link_of(job) == people["ann"].id
    again = map_key(conn, people, "ann", " jira:k ")
    assert (again.status, again.body["linked"]) == (200, 0)
    listed = api.admin_list_identities(request(conn, people["root"], params={"id": str(people["ann"].id)}))
    assert [(r["requester_key"], r["label"], r["source"]) for r in listed.body] == [("jira:k", "Ann K.", "jira")]


def test_admin_list_names_the_newest_job_source(conn, scopes, people):
    insert(conn, requester("bitbucket:account:{u1}", display_name="Rev"), scopes["av1"], source="bitbucket_comments")
    map_key(conn, people, "ann", "bitbucket:account:{u1}")
    map_key(conn, people, "ann", "jira:none")  # no job yet: the key's prefix
    listed = api.admin_list_identities(request(conn, people["root"], params={"id": str(people["ann"].id)}))
    assert [(r["source"], r["label"]) for r in listed.body] == [("bitbucket_comments", "Rev"), ("jira", "jira:none")]
    own = api.profile_identities(request(conn, people["ann"]))
    assert [r["source"] for r in own.body] == ["bitbucket", "jira"]


def test_taken_key_is_409_with_code(conn, people):
    map_key(conn, people, "ann", "jira:k")
    refused = map_key(conn, people, "bob", "jira:k")
    assert (refused.status, refused.body["code"]) == (409, "IDENTITY_TAKEN")
    bad = map_key(conn, people, "bob", "user:1")
    assert (bad.status, bad.body["code"]) == (400, "REQUESTER_KEY_INVALID")
    lone = map_key(conn, people, "bob", "jira:\ud800")  # JSON may carry a lone surrogate; UTF-8 cannot
    assert (lone.status, lone.body["code"]) == (400, "REQUESTER_KEY_INVALID")


@pytest.mark.parametrize("who", ["ann", "sam"])
def test_non_admin_cannot_map(conn, people, who):
    refused = map_key(conn, people, who, "jira:k", as_="sam")
    assert (refused.status, refused.body["code"]) == (403, "FORBIDDEN")


def test_non_admin_cannot_list_requesters(conn, people):
    assert api.admin_requesters(request(conn, people["sam"])).status == 403
    assert api.admin_requesters(request(conn, people["root"], query={"q": "x"})).status == 200


def test_non_admin_cannot_read_identities_of_another_user(conn, people):
    got = api.admin_list_identities(request(conn, people["sam"], params={"id": str(people["ann"].id)}))
    assert got.status == 403


@pytest.mark.parametrize("revoke", ["demote", "session", "deactivate"])
def test_admin_reads_recheck_the_actor(conn, people, revoke):
    """A read that passed the route check re-reads the actor in its transaction (SEC-7)."""
    req_list = request(conn, people["root"], params={"id": str(people["ann"].id)})
    req_opts = request(conn, people["root"], query={"q": ""})
    accounts.create_user(conn, "root2@example.com", "admin", PASSWORD)
    with conn.cursor() as cur:
        if revoke == "demote":
            cur.execute("UPDATE `user` SET role = 'user' WHERE id = %s", (people["root"].id,))
        elif revoke == "session":
            cur.execute("UPDATE session SET revoked_at = NOW() WHERE user_id = %s", (people["root"].id,))
        else:
            cur.execute("UPDATE `user` SET is_active = 0 WHERE id = %s", (people["root"].id,))
    conn.commit()
    for got in (api.admin_list_identities(req_list), api.admin_requesters(req_opts)):
        assert (got.status, got.body["code"]) == (403, "FORBIDDEN")


def test_admin_unmaps_and_gets_moved(conn, scopes, people):
    jobs = [insert(conn, requester("jira:k", "bob@example.com"), scopes["av1"]) for _ in range(2)]
    ident = map_key(conn, people, "ann", "jira:k").body["identity"]["id"]
    params = {"id": str(people["ann"].id), "iid": str(ident)}
    assert api.admin_unmap_identity(request(conn, people["sam"], params=params)).status == 403
    done = api.admin_unmap_identity(request(conn, people["root"], params=params))
    assert (done.status, done.body) == (200, {"moved": 2})
    assert [link_of(j) for j in jobs] == [people["bob"].id] * 2
    gone = api.admin_unmap_identity(request(conn, people["root"], params=params))
    assert (gone.status, gone.body["code"]) == (404, "NOT_FOUND")


def test_profile_lists_only_own(conn, people):
    map_key(conn, people, "ann", "jira:a")
    map_key(conn, people, "bob", "jira:b")
    got = api.profile_identities(request(conn, people["ann"]))
    assert [r["requester_key"] for r in got.body] == ["jira:a"]


def test_profile_shows_no_job_fields(conn, scopes, people):
    insert(conn, requester("jira:a", "secret.person@example.com", display_name="Secret Person"), scopes["av2"])
    map_key(conn, people, "ann", "jira:a")
    [row] = api.profile_identities(request(conn, people["ann"])).body
    assert set(row) == {"id", "requester_key", "source", "created_at"}
    assert "secret" not in str(row).lower()
