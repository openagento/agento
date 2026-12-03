"""Client address (SEC-12) and the one-time token routes at the HTTP edge."""
from __future__ import annotations

import httpx
import pytest

from agento.framework.access import account_flows, accounts
from agento.web import api, rate_limit, security, server

from .conftest import TOKEN, panel_headers

SECRET = "proxy-secret-value"
BASE_HEADERS = {"X-Agento-Proxy-Auth": SECRET}


@pytest.fixture(autouse=True)
def proxy_secret(web, tmp_path, monkeypatch):
    (tmp_path / "proxy-secret").write_text(SECRET)
    monkeypatch.setattr(rate_limit, "count_within", lambda *a, **k: rate_limit.Decision(True))  # no database


@pytest.mark.parametrize(("headers", "peer", "expected"), [
    ({"X-Agento-Client-Ip": "203.0.113.7", "X-Agento-Proxy-Auth": SECRET}, "10.0.0.2", "203.0.113.7"),
    ({"X-Agento-Client-Ip": "2001:db8::1", "X-Agento-Proxy-Auth": SECRET}, "10.0.0.2", "2001:db8::1"),
    ({"X-Agento-Client-Ip": "203.0.113.7"}, "10.0.0.2", "10.0.0.2"),                       # no secret
    ({"X-Agento-Client-Ip": "203.0.113.7", "X-Agento-Proxy-Auth": "wrong"}, "10.0.0.2", "10.0.0.2"),
    ({"X-Agento-Client-Ip": "not an ip", "X-Agento-Proxy-Auth": SECRET}, "10.0.0.2", "10.0.0.2"),
    ({"X-Agento-Client-Ip": "1.2.3.4, 5.6.7.8", "X-Agento-Proxy-Auth": SECRET}, "10.0.0.2", "10.0.0.2"),
    ({"X-Agento-Proxy-Auth": SECRET}, "10.0.0.2", "10.0.0.2"),
])
def test_the_client_ip_is_trusted_only_with_the_proxy_secret(headers, peer, expected):
    assert server._client_ip(headers, peer) == expected


def _address_keys(counted):
    return [b.key for batch in counted for b in batch if b.kind == "address"]


def test_two_clients_behind_the_proxy_get_two_address_buckets(web, counted):
    for ip in ("203.0.113.7", "203.0.113.8", "203.0.113.7"):
        httpx.get(f"{web}/api/session", headers={**BASE_HEADERS, "X-Agento-Client-Ip": ip})
    keys = _address_keys(counted)
    assert len(keys) == 3 and keys[0] == keys[2] and keys[0] != keys[1]


def test_a_forged_client_ip_without_the_secret_names_no_bucket(web, counted):
    httpx.get(f"{web}/api/session", headers={"X-Agento-Client-Ip": "203.0.113.7"})
    httpx.get(f"{web}/api/session", headers={"X-Agento-Client-Ip": "203.0.113.8"})
    keys = _address_keys(counted)
    assert len(keys) == 2 and keys[0] == keys[1]  # both fall back to the one socket peer


TOKEN_OK = "t" * 43
IP = "203.0.113.7"
ROUTES = [("/api/password-reset/confirm", "confirm_reset"), ("/api/invitations/accept", "accept_invite")]


def _proxied(cookie: bool) -> dict:
    return {"headers": panel_headers(**BASE_HEADERS, **{"X-Agento-Client-Ip": IP}),
            "cookies": {security.SESSION_COOKIE: TOKEN} if cookie else {}}


@pytest.mark.parametrize("cookie", [False, True])
@pytest.mark.parametrize(("path", "flow"), ROUTES)
def test_a_rejected_token_counts_against_the_client_address_with_or_without_a_cookie(web, monkeypatch, path, flow, cookie):
    failures = []
    monkeypatch.setattr(rate_limit, "record_auth_failure", lambda conn, buckets, **kw: failures.append(buckets))

    def refuse(conn, token, password):
        raise accounts.AccessError("this link is not valid", code="TOKEN_INVALID")

    monkeypatch.setattr(account_flows, flow, refuse)
    r = httpx.post(f"{web}{path}", json={"token": TOKEN_OK, "password": "correct horse battery"}, **_proxied(cookie))
    assert r.status_code == 400 and r.json()["code"] == "TOKEN_INVALID"
    assert len(failures) == 1
    assert rate_limit.bucket("address", IP) in failures[0]  # the client address, not the proxy's


@pytest.mark.parametrize("token", ["x", "t" * 42, "t" * 44, "t" * 42 + "!", ""])
@pytest.mark.parametrize(("path", "flow"), ROUTES)
def test_a_malformed_token_is_refused_before_any_flow_runs_and_counts_as_a_failure(web, monkeypatch, path, flow, token):
    failures = []
    monkeypatch.setattr(rate_limit, "record_auth_failure", lambda conn, buckets, **kw: failures.append(buckets))
    monkeypatch.setattr(account_flows, flow, lambda *a: pytest.fail("the flow ran"))
    r = httpx.post(f"{web}{path}", json={"token": token, "password": "correct horse battery"}, **_proxied(False))
    assert r.status_code == 400 and r.json()["code"] == "TOKEN_INVALID"
    assert rate_limit.bucket("address", IP) in failures[0]


@pytest.mark.parametrize(("path", "kind", "flow", "below"), [
    ("/api/password-reset/confirm", "reset_token", "confirm_reset", 200),
    ("/api/invitations/accept", "invite_token", "accept_invite", 400),
])
def test_each_route_counts_its_own_token_bucket_and_refuses_over_the_ceiling(web, monkeypatch, path, kind, flow, below):
    counted_calls, flow_calls = [], []

    def count(conn, bucket, *, limit, window_seconds, cfg=None):
        counted_calls.append((bucket, limit, window_seconds))
        return rate_limit.Decision(len(counted_calls) <= 10, 30)

    def run(conn, token, password):
        flow_calls.append(token)
        if flow == "accept_invite":  # a refusal that is not a bad token, so no session is built
            raise accounts.AccessError("password is too short", code="PASSWORD_INVALID")

    monkeypatch.setattr(rate_limit, "count_within", count)
    monkeypatch.setattr(account_flows, flow, run)
    post = lambda: httpx.post(f"{web}{path}", json={"token": TOKEN_OK, "password": "correct horse battery"},  # noqa: E731
                              **_proxied(False))
    r = post()
    assert r.status_code == below and flow_calls == [TOKEN_OK]
    assert counted_calls == [(rate_limit.bucket(kind, TOKEN_OK), 10, 3600)]
    counted_calls.extend([None] * 10)  # the next try is over the ceiling
    r = post()
    assert r.status_code == 429 and r.json()["code"] == "RATE_LIMITED"
    assert flow_calls == [TOKEN_OK]  # no extra call


def test_another_refusal_is_not_counted_as_a_failed_authentication(web, monkeypatch):
    failures = []
    monkeypatch.setattr(rate_limit, "record_auth_failure", lambda conn, buckets, **kw: failures.append(buckets))
    monkeypatch.setattr(rate_limit, "count_within", lambda *a, **k: rate_limit.Decision(True))

    def refuse(conn, token, password):
        raise accounts.AccessError("password is too short", code="PASSWORD_INVALID")

    monkeypatch.setattr(account_flows, "confirm_reset", refuse)
    r = httpx.post(f"{web}/api/password-reset/confirm", json={"token": TOKEN_OK, "password": "short"},
                   headers=panel_headers())
    assert r.status_code == 400 and failures == []


def test_reset_request_answers_202_for_every_address_and_limits_per_address_and_per_ip(web, monkeypatch):
    queued, calls = [], []
    monkeypatch.setattr(account_flows, "enqueue_reset", lambda connect, name, origin: queued.append(name) or True)

    def count(conn, bucket, *, limit, window_seconds, cfg=None):
        calls.append((bucket.kind, limit, window_seconds))
        return rate_limit.Decision(len([c for c in calls if c[0] == bucket.kind]) <= limit)

    monkeypatch.setattr(rate_limit, "count_within", count)
    post = lambda name: httpx.post(f"{web}/api/password-reset/request", json={"username": name},  # noqa: E731
                                   headers=panel_headers())
    for _ in range(5):
        r = post("a@example.com")
        assert (r.status_code, r.json()) == (202, {})
    assert {kind for kind, *_ in calls} == {"reset_ip", "reset_address"}
    assert {(limit, window) for _, limit, window in calls} == {(5, 3600)}
    assert post("a@example.com").status_code == 429
    assert httpx.post(f"{web}/api/password-reset/request", json={"username": 5},
                      headers=panel_headers()).status_code == 400
    assert queued == ["a@example.com"] * 5


def test_the_public_account_routes_need_no_csrf_token_but_keep_the_origin_check(web, monkeypatch):
    monkeypatch.setattr(account_flows, "enqueue_reset", lambda *a: True)
    monkeypatch.setattr(rate_limit, "count_within", lambda *a, **k: rate_limit.Decision(True))
    ok = httpx.post(f"{web}/api/password-reset/request", json={"username": "a@example.com"},
                    headers=panel_headers())
    assert ok.status_code == 202
    bad = httpx.post(f"{web}/api/password-reset/request", json={"username": "a@example.com"},
                     headers={"Origin": "https://evil.example.com", "Sec-Fetch-Site": "cross-site"})
    assert bad.status_code == 403


NEW_ROUTES = {
    ("POST", "^/api/password-reset/request$"): ("login", "anonymous"),
    ("POST", "^/api/password-reset/confirm$"): ("login", "anonymous"),
    ("POST", "^/api/invitations/accept$"): ("login", "anonymous"),
    ("POST", "^/api/profile/password$"): ("session", "self"),
    ("POST", "^/api/admin/users:invite$"): ("session", "admin.users.invite"),
    ("POST", "^/api/admin/users:set-role$"): ("session", "admin.users.edit"),
    ("POST", r"^/api/admin/users/(?P<id>[0-9]{1,10})/invite$"): ("session", "admin.users.invite"),
    ("DELETE", r"^/api/admin/users/(?P<id>[0-9]{1,10})$"): ("session", "admin.users.invite"),
    ("POST", r"^/api/admin/users/(?P<id>[0-9]{1,10})/reset$"): ("session", "admin.users.edit"),
}


def test_the_nine_new_routes_are_registered_with_the_expected_auth_and_acl():
    got = {(r.method, r.pattern.pattern): (r.auth, r.acl) for r in api.ROUTES}
    assert {key: got.get(key) for key in NEW_ROUTES} == NEW_ROUTES
