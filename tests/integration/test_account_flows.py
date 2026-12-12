"""Change password, reset, invite, bulk role and rename against a real MySQL (framework/access/account_flows.py)."""
# ruff: noqa: F811
from __future__ import annotations

import dataclasses
import json
import logging
import queue
import re
import threading

import pymysql
import pytest

from agento.framework import mail
from agento.framework.access import account_flows, accounts, sessions
from agento.framework.access.accounts import AccessError
from agento.framework.toolbox_capability import token_hash
from tests.unit.framework.test_mail import FakeSMTP, FakeSMTPSSL
from tests.waiting import wait_until

from .access_fixtures import conn  # noqa: F401 (fixture)
from .conftest import _test_connection

REAL_ACCOUNT_SETUP = mail.account_setup  # before the autouse fixture replaces it

PASSWORD = "correct horse battery"
OTHER = "another long password"
BASE = "https://panel.example.com"
ORIGIN = BASE
RELAY = mail.Relay(host="smtp.example.com", port=587, user="u", password="p", from_addr="from@example.com",
                   reply_to="", legacy=False)
ROOT = "root@example.com"


@pytest.fixture(autouse=True)
def relay(monkeypatch):
    """A configured relay and an honest SMTP double (STARTTLS before AUTH before send)."""
    FakeSMTP.log = []
    FakeSMTP.offers_starttls = True
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTPSSL)
    monkeypatch.setattr(mail, "account_setup", lambda c, origin: (RELAY, BASE) if origin == ORIGIN else None)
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


def sent():
    return [e[1] for e in FakeSMTP.log if e[0] == "send"]


def text_of(msg) -> str:
    return msg.get_body(("plain",)).get_content()


def token_of(msg) -> str:
    return re.search(r"#(\S+)", text_of(msg)).group(1)


def last_token(to: str) -> str:
    assert wait_until(lambda: any(m["To"] == to for m in sent()))
    return token_of([m for m in sent() if m["To"] == to][-1])


def admin(conn, name=ROOT):
    return accounts.create_user(conn, name, "admin", PASSWORD)


def actor(user):
    return (user.id, user.role)


def one(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def tokens(conn, user_id):
    return one(conn, "SELECT COUNT(*) AS n FROM account_token WHERE user_id = %s", (user_id,))["n"]


def age(conn, user_id, seconds):
    with conn.cursor() as cur:
        cur.execute("UPDATE account_token SET expires_at = NOW() - INTERVAL %s SECOND WHERE user_id = %s",
                    (seconds, user_id))


def invited(conn, name="new@example.com", role="user", boss=None, locale=None):
    boss = boss or admin(conn)
    user = account_flows.invite(conn, name, role, locale, actor=actor(boss), panel_origin=ORIGIN)
    return user, last_token(name)


def live_sessions(conn, user_id):
    return one(conn, "SELECT COUNT(*) AS n FROM session WHERE user_id = %s AND revoked_at IS NULL", (user_id,))["n"]


# --- username shape -------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["admin", "a.b-c_d", "alice@example.com", "a+tag@example.com", "x" * 191])
def test_the_username_shape_allows_a_plain_name_and_an_email(conn, name):
    assert accounts.create_user(conn, name, "user", PASSWORD).username == name
    assert accounts.authenticate(conn, name, PASSWORD) is not None
    assert sessions.sign_in(conn, name, PASSWORD) is not None


@pytest.mark.parametrize("name", ["", "A@b.com", "a b@c.com", "@a.com", "+a@b.com", "x" * 192, "a\nb@c.com"])
def test_the_username_shape_refuses(conn, name):
    with pytest.raises(AccessError) as caught:
        accounts.create_user(conn, name, "user", PASSWORD)
    assert caught.value.code == "USERNAME_INVALID"


# --- invite ---------------------------------------------------------------------------------

def test_invite_makes_a_pending_account_and_mails_a_fragment_link(conn):
    boss = admin(conn)
    user = account_flows.invite(conn, "new@example.com", "user", "pl", actor=actor(boss), panel_origin=ORIGIN)
    assert (user.invite_status, user.ui_locale) == ("open", "pl")
    assert one(conn, "SELECT password_hash, invited_at IS NOT NULL AS inv FROM `user` WHERE id = %s", (user.id,)) == {
        "password_hash": None, "inv": 1}
    assert wait_until(lambda: len(sent()) == 1)
    msg = sent()[0]
    assert msg["To"] == "new@example.com" and msg["Subject"] == "Zaproszenie do Agento"
    assert f"{BASE}/invite#" in text_of(msg)
    stored = one(conn, "SELECT token_hash FROM account_token WHERE user_id = %s", (user.id,))["token_hash"]
    assert token_of(msg) not in stored and len(stored) == 64  # only the SHA-256 is stored
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == user.id] == ["open"]


def test_the_invite_language_is_the_instance_language_when_the_admin_picks_none(conn):
    user, _ = invited(conn)
    assert user.ui_locale == "en"


def test_accept_sets_the_password_signs_in_and_spends_the_token(conn, audit):
    user, token = invited(conn)
    session, raw = account_flows.accept_invite(conn, token, PASSWORD)
    assert session.user.id == user.id and sessions.lookup_session(conn, raw).user.id == user.id
    assert accounts.authenticate(conn, "new@example.com", PASSWORD) is not None
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == user.id] == ["none"]
    with pytest.raises(AccessError) as caught:
        account_flows.accept_invite(conn, token, OTHER)
    assert caught.value.code == "TOKEN_INVALID"
    assert {"event": "invite_accepted", "user_id": user.id, "actor_user_id": None} in audit


def test_an_invite_token_expires_after_seven_days(conn):
    user, token = invited(conn)
    ttl = one(conn, "SELECT TIMESTAMPDIFF(HOUR, NOW(), expires_at) AS h FROM account_token WHERE user_id = %s",
              (user.id,))["h"]
    assert 166 <= ttl <= 168
    age(conn, user.id, 1)
    with pytest.raises(AccessError) as caught:
        account_flows.accept_invite(conn, token, PASSWORD)
    assert caught.value.code == "TOKEN_INVALID"
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == user.id] == ["expired"]


def test_a_bad_password_does_not_spend_the_token(conn):
    _, token = invited(conn)
    with pytest.raises(AccessError) as caught:
        account_flows.accept_invite(conn, token, "short")
    assert caught.value.code == "PASSWORD_INVALID"
    assert account_flows.accept_invite(conn, token, PASSWORD)


def test_resend_gives_a_new_token_and_kills_the_old_one(conn):
    user, old = invited(conn)
    FakeSMTP.log.clear()
    account_flows.resend(conn, user.id, actor=actor(accounts.get_user_by_username(conn, ROOT)), panel_origin=ORIGIN)
    new = last_token("new@example.com")
    assert new != old and tokens(conn, user.id) == 1
    with pytest.raises(AccessError):
        account_flows.accept_invite(conn, old, PASSWORD)
    assert account_flows.accept_invite(conn, new, PASSWORD)


def test_two_concurrent_accepts_of_one_token_have_one_winner(conn):
    _, token = invited(conn)
    results = []

    def accept():
        c = _test_connection(autocommit=True)
        try:
            results.append(account_flows.accept_invite(c, token, PASSWORD))
        except AccessError as exc:
            results.append(exc.code)
        finally:
            c.close()

    threads = [threading.Thread(target=accept) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert results.count("TOKEN_INVALID") == 7


def test_a_deactivated_pending_account_is_expired_and_cannot_accept(conn):
    user, token = invited(conn)
    accounts.set_active(conn, user.id, False)
    assert tokens(conn, user.id) == 0  # deactivation kills the tokens
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == user.id] == ["expired"]
    with pytest.raises(AccessError) as caught:
        account_flows.resend(conn, user.id, actor=actor(accounts.get_user_by_username(conn, ROOT)),
                             panel_origin=ORIGIN)
    assert caught.value.code == "USER_INACTIVE"
    with pytest.raises(AccessError):
        account_flows.accept_invite(conn, token, PASSWORD)


def test_an_inactive_account_cannot_consume_a_token_and_the_token_stays_unspent(conn):
    user, token = invited(conn)
    with conn.cursor() as cur:  # a token that outlived deactivation (a raw write, as a race would leave)
        cur.execute("UPDATE `user` SET is_active = 0 WHERE id = %s", (user.id,))
    with pytest.raises(AccessError):
        account_flows.accept_invite(conn, token, PASSWORD)
    assert one(conn, "SELECT used_at FROM account_token WHERE user_id = %s", (user.id,))["used_at"] is None


def test_provenance_a_legacy_account_with_no_password_is_never_touched(conn):
    boss = admin(conn)
    legacy = accounts.create_user(conn, "legacy@example.com", "user", None)
    for call in (lambda: account_flows.resend(conn, legacy.id, actor=actor(boss), panel_origin=ORIGIN),
                 lambda: account_flows.revoke(conn, legacy.id, actor=actor(boss))):
        with pytest.raises(AccessError) as caught:
            call()
        assert caught.value.code == "NOT_INVITED"
    assert accounts.get_user(conn, legacy.id) is not None
    forged = "L" * 43
    with conn.cursor() as cur:  # a live invite token forged into the table for it, and we submit THAT token
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
                    " VALUES (%s, 'invite', %s, NOW() + INTERVAL 1 HOUR)", (legacy.id, token_hash(forged)))
    with pytest.raises(AccessError) as caught:
        account_flows.accept_invite(conn, forged, PASSWORD)
    assert caught.value.code == "TOKEN_INVALID"
    assert one(conn, "SELECT used_at FROM account_token WHERE user_id = %s", (legacy.id,))["used_at"] is None
    assert one(conn, "SELECT password_hash FROM `user` WHERE id = %s", (legacy.id,))["password_hash"] is None
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == legacy.id] == ["none"]


def test_a_reset_token_cannot_activate_a_pending_invite(conn):
    user, _ = invited(conn)
    boss = accounts.get_user_by_username(conn, ROOT)
    with pytest.raises(AccessError):
        account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
                    " VALUES (%s, 'reset', %s, NOW() + INTERVAL 1 HOUR)", (user.id, token_hash("forged")))
    with pytest.raises(AccessError) as caught:
        account_flows.confirm_reset(conn, "forged", PASSWORD)
    assert caught.value.code == "TOKEN_INVALID"
    assert one(conn, "SELECT password_hash FROM `user` WHERE id = %s", (user.id,))["password_hash"] is None


def test_an_expired_invite_is_resendable_after_its_rows_are_purged(conn):
    user, _ = invited(conn)
    age(conn, user.id, 40 * 86400)
    account_flows.purge_expired(conn)
    assert tokens(conn, user.id) == 0
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == user.id] == ["expired"]
    account_flows.resend(conn, user.id, actor=actor(accounts.get_user_by_username(conn, ROOT)), panel_origin=ORIGIN)
    assert [u.invite_status for u in accounts.list_users(conn) if u.id == user.id] == ["open"]


def test_purge_is_bounded_and_keeps_recent_rows(conn):
    user, _ = invited(conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at) VALUES (%s, 'reset', %s,"
                    " NOW() - INTERVAL 31 DAY)", (user.id, "b" * 64))
        for i in range(150):
            cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at) VALUES (%s, 'reset', %s,"
                        " NOW() - INTERVAL 40 DAY)", (user.id, f"{i:064d}"))
    account_flows.purge_expired(conn)
    assert tokens(conn, user.id) == 1 + 151 - account_flows.PURGE_BATCH


def test_revoke_deletes_the_pending_account_with_open_and_expired_tokens(conn, audit):
    boss = admin(conn)
    user, _ = invited(conn, boss=boss)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at) VALUES (%s, 'invite', %s,"
                    " NOW() - INTERVAL 1 DAY)", (user.id, "c" * 64))
    account_flows.revoke(conn, user.id, actor=actor(boss))
    assert accounts.get_user(conn, user.id) is None and tokens(conn, user.id) == 0
    assert {"event": "invite_revoked", "user_id": user.id, "actor_user_id": boss.id} in audit


def test_invite_refusals(conn):
    boss = admin(conn)
    for name in ("plain", "a@@b.com", "a@b", "x@y.com,z@y.com", "Bad@Example.com"):
        with pytest.raises(AccessError) as caught:
            account_flows.invite(conn, name, "user", None, actor=actor(boss), panel_origin=ORIGIN)
        assert caught.value.code == "USERNAME_INVALID", name
    with pytest.raises(AccessError) as caught:
        account_flows.invite(conn, "a@b.com", "nope", None, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "ROLE_UNKNOWN"
    with pytest.raises(AccessError) as caught:
        account_flows.invite(conn, "a@b.com", "user", "xx", actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "LOCALE_UNSUPPORTED"
    account_flows.invite(conn, "a@b.com", "user", None, actor=actor(boss), panel_origin=ORIGIN)
    with pytest.raises(AccessError) as caught:
        account_flows.invite(conn, "a@b.com", "user", None, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "USERNAME_TAKEN"
    assert wait_until(lambda: mail._SLOTS._value == mail.MAX_QUEUED)  # a refusal frees its slot


def test_a_delegated_actor_cannot_touch_an_admin_target_or_give_the_admin_role(conn):
    boss = admin(conn)
    accounts.create_role(conn, "support", "Support")
    # every account leaf, so only the admin-target rule can refuse (SEC-7)
    accounts.set_role_grants(conn, "support", tools=[], operations=[
        "admin.users.invite", "admin.users.edit", "admin.users.create"])
    helper = accounts.create_user(conn, "helper@example.com", "support", PASSWORD)
    pending_admin, _ = invited(conn, "padmin@example.com", "admin", boss=boss)
    full = admin(conn, "full@example.com")
    for call in (
        lambda: account_flows.invite(conn, "x@y.com", "admin", None, actor=actor(helper), panel_origin=ORIGIN),
        lambda: account_flows.resend(conn, pending_admin.id, actor=actor(helper), panel_origin=ORIGIN),
        lambda: account_flows.revoke(conn, pending_admin.id, actor=actor(helper)),
        lambda: account_flows.send_reset(conn, full.id, actor=actor(helper), panel_origin=ORIGIN),
        lambda: accounts.update_user(conn, full.id, active=False, actor=actor(helper)),
        lambda: accounts.update_user(conn, pending_admin.id, role="user", actor=actor(helper)),
        lambda: accounts.create_user(conn, "mk@example.com", "admin", PASSWORD, actor=actor(helper)),
    ):
        with pytest.raises(AccessError, match="not allowed"):
            call()
    assert account_flows.bulk_set_role(conn, [full.id], "user", actor=actor(helper))[0]["code"] == "FORBIDDEN"
    assert accounts.get_user(conn, pending_admin.id) is not None


# --- mail setup and slots ---------------------------------------------------------------------

def test_no_mail_setup_stores_nothing(conn, monkeypatch):
    boss = admin(conn)
    monkeypatch.setattr(mail, "account_setup", lambda c, origin: None)
    with pytest.raises(AccessError) as caught:
        account_flows.invite(conn, "new@example.com", "user", None, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "MAIL_NOT_CONFIGURED"
    assert accounts.get_user_by_username(conn, "new@example.com") is None


def test_a_public_url_that_is_not_the_panel_origin_sends_no_mail(conn):
    boss = admin(conn)
    with pytest.raises(AccessError) as caught:  # the double returns None for another origin
        account_flows.invite(conn, "new@example.com", "user", None, actor=actor(boss),
                             panel_origin="https://evil.example.com")
    assert caught.value.code == "MAIL_NOT_CONFIGURED"


def test_no_free_slot_is_mail_busy_and_nothing_is_stored(conn, monkeypatch):
    boss = admin(conn)
    monkeypatch.setattr(mail, "reserve", lambda: None)
    with pytest.raises(AccessError) as caught:
        account_flows.invite(conn, "new@example.com", "user", None, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "MAIL_BUSY"
    assert accounts.get_user_by_username(conn, "new@example.com") is None


def test_concurrent_invites_never_commit_without_a_slot(conn, monkeypatch):
    boss = admin(conn)
    monkeypatch.setattr(mail, "_SLOTS", threading.BoundedSemaphore(3))
    gate = threading.Event()
    real = mail.send
    monkeypatch.setattr(mail, "send", lambda *a, **k: (gate.wait(10), real(*a, **k)))
    outcomes = []

    def go(i):
        c = _test_connection(autocommit=True)
        try:
            account_flows.invite(c, f"u{i}@example.com", "user", None, actor=actor(boss), panel_origin=ORIGIN)
            outcomes.append("ok")
        except AccessError as exc:
            outcomes.append(exc.code)
        finally:
            c.close()

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    wait_until(lambda: len(outcomes) == 8)
    rows = one(conn, "SELECT COUNT(*) AS n FROM `user` WHERE username LIKE 'u%%@example.com'")["n"]
    gate.set()
    [t.join(20) for t in threads]
    assert outcomes.count("ok") == rows <= 3 and outcomes.count("MAIL_BUSY") == 8 - rows
    assert wait_until(lambda: mail._SLOTS._value == 3)


def test_a_mail_that_fails_to_send_is_only_logged(conn, monkeypatch):
    boss = admin(conn)
    FakeSMTP.offers_starttls = False  # a relay with no TLS: account mail fails closed
    account_flows.invite(conn, "new@example.com", "user", None, actor=actor(boss), panel_origin=ORIGIN)
    assert wait_until(lambda: mail._SLOTS._value == mail.MAX_QUEUED)
    assert sent() == []


# --- reset --------------------------------------------------------------------------------------

def test_reset_request_answers_the_same_path_for_a_known_and_an_unknown_address(conn, audit):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    assert account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN) is True
    assert account_flows.request_reset(conn, "nobody@example.com", panel_origin=ORIGIN) is False
    assert account_flows.request_reset(conn, "not an address", panel_origin=ORIGIN) is False
    assert wait_until(lambda: len(sent()) == 1) and sent()[0]["To"] == "alice@example.com"
    assert f"{BASE}/reset#" in text_of(sent()[0])
    assert audit == [{"event": "password_reset_requested", "user_id": user.id, "actor_user_id": None}]


def test_reset_needs_an_active_account_with_a_password(conn):
    accounts.create_user(conn, "nopass@example.com", "user", None)
    inactive = accounts.create_user(conn, "off@example.com", "user", PASSWORD)
    accounts.set_active(conn, inactive.id, False)
    assert account_flows.request_reset(conn, "nopass@example.com", panel_origin=ORIGIN) is False
    assert account_flows.request_reset(conn, "off@example.com", panel_origin=ORIGIN) is False
    boss = admin(conn)
    for target in (inactive.id,):
        with pytest.raises(AccessError) as caught:
            account_flows.send_reset(conn, target, actor=actor(boss), panel_origin=ORIGIN)
        assert caught.value.code == "USER_INACTIVE"
    assert sent() == []


def test_confirm_reset_sets_the_password_revokes_all_sessions_and_signs_nobody_in(conn, audit):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    sessions.create_session(conn, user)
    sessions.create_session(conn, user)
    account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN)
    token = last_token("alice@example.com")
    assert account_flows.confirm_reset(conn, token, OTHER) is None
    assert live_sessions(conn, user.id) == 0
    assert accounts.authenticate(conn, "alice@example.com", OTHER) is not None
    assert accounts.authenticate(conn, "alice@example.com", PASSWORD) is None
    with pytest.raises(AccessError) as caught:  # single use
        account_flows.confirm_reset(conn, token, PASSWORD)
    assert caught.value.code == "TOKEN_INVALID"
    assert {"event": "password_reset_done", "user_id": user.id, "actor_user_id": None} in audit


def test_a_reset_token_lives_one_hour_and_a_new_one_kills_the_old(conn):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN)
    first = last_token("alice@example.com")
    ttl = one(conn, "SELECT TIMESTAMPDIFF(MINUTE, NOW(), expires_at) AS m FROM account_token WHERE user_id = %s",
              (user.id,))["m"]
    assert 58 <= ttl <= 60
    FakeSMTP.log.clear()
    account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN)
    second = last_token("alice@example.com")
    assert second != first and tokens(conn, user.id) == 1
    with pytest.raises(AccessError):
        account_flows.confirm_reset(conn, first, OTHER)
    age(conn, user.id, 1)
    with pytest.raises(AccessError):
        account_flows.confirm_reset(conn, second, OTHER)


def test_an_admin_reset_for_a_user_mails_the_link_and_logs_the_actor(conn, audit):
    boss = admin(conn)
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
    last_token("alice@example.com")
    assert {"event": "password_reset_requested", "user_id": user.id, "actor_user_id": boss.id} in audit


def test_the_mail_language_is_the_language_of_the_recipient(conn):
    user = accounts.create_user(conn, "pl@example.com", "user", PASSWORD)
    accounts.set_ui_locale(conn, user.id, "pl")
    account_flows.request_reset(conn, "pl@example.com", panel_origin=ORIGIN)
    assert wait_until(lambda: sent()) and sent()[0]["Subject"] == "Zmiana hasła w Agento"


def test_the_reset_queue_is_bounded_and_the_worker_serves_it(conn, monkeypatch):
    accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    monkeypatch.setattr(account_flows, "_RESETS", queue.Queue(maxsize=1))
    monkeypatch.setattr(account_flows, "_WORKER", threading.current_thread())  # alive, takes nothing
    assert account_flows.enqueue_reset(lambda: conn, "a@b.com", ORIGIN) is True
    assert account_flows.enqueue_reset(lambda: conn, "b@b.com", ORIGIN) is False
    monkeypatch.setattr(account_flows, "_RESETS", queue.Queue(maxsize=5))
    monkeypatch.setattr(account_flows, "_WORKER", None)
    opened = []
    monkeypatch.setattr(conn.__class__, "close", lambda self: None, raising=False)

    def connect():
        opened.append(1)
        return _test_connection(autocommit=True)

    assert account_flows.enqueue_reset(connect, "alice@example.com", ORIGIN) is True
    assert wait_until(lambda: sent()) and opened


# --- change password -----------------------------------------------------------------------------

def test_change_password_keeps_the_current_session_and_ends_the_others(conn, audit):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    here, _ = sessions.create_session(conn, user)
    elsewhere, _ = sessions.create_session(conn, user)
    account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN)
    account_flows.change_password(conn, user.id, here.id, PASSWORD, OTHER)
    assert one(conn, "SELECT revoked_at FROM session WHERE id = %s", (here.id,))["revoked_at"] is None
    assert one(conn, "SELECT revoked_at FROM session WHERE id = %s", (elsewhere.id,))["revoked_at"] is not None
    assert accounts.authenticate(conn, "alice@example.com", OTHER) is not None
    assert tokens(conn, user.id) == 0  # outstanding links die
    assert {"event": "password_changed", "user_id": user.id, "actor_user_id": user.id} in audit


@pytest.mark.parametrize(("current", "new", "code"), [
    ("wrong password!!", OTHER, "PASSWORD_WRONG"), (PASSWORD, "short", "PASSWORD_INVALID"),
    (PASSWORD, "x" * 1025, "PASSWORD_INVALID"),
])
def test_change_password_policy(conn, current, new, code):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    here, _ = sessions.create_session(conn, user)
    with pytest.raises(AccessError) as caught:
        account_flows.change_password(conn, user.id, here.id, current, new)
    assert caught.value.code == code
    assert accounts.authenticate(conn, "alice@example.com", PASSWORD) is not None


def test_change_password_needs_a_live_session_of_the_same_account(conn):
    alice = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    bob = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    bobs, _ = sessions.create_session(conn, bob)
    mine, _ = sessions.create_session(conn, alice)
    sessions.revoke_session(conn, mine.id)
    expired, _ = sessions.create_session(conn, alice)
    with conn.cursor() as cur:
        cur.execute("UPDATE session SET expires_at = NOW() - INTERVAL 1 SECOND WHERE id = %s", (expired.id,))
    for sid in (bobs.id, mine.id, expired.id, "missing"):
        with pytest.raises(AccessError, match="not allowed"):
            account_flows.change_password(conn, alice.id, sid, PASSWORD, OTHER)
    assert accounts.authenticate(conn, "alice@example.com", PASSWORD) is not None


def test_change_racing_logout_and_reset_ends_in_a_consistent_state(conn):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    here, _ = sessions.create_session(conn, user)
    account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN)
    token = last_token("alice@example.com")
    outcome = {}

    def run(name, fn):
        c = _test_connection(autocommit=True)
        try:
            fn(c)
            outcome[name] = "ok"
        except AccessError as exc:
            outcome[name] = exc.code
        finally:
            c.close()

    jobs = [("change", lambda c: account_flows.change_password(c, user.id, here.id, PASSWORD, OTHER)),
            ("logout", lambda c: sessions.revoke_session(c, here.id)),
            ("reset", lambda c: account_flows.confirm_reset(c, token, "third long password"))]
    threads = [threading.Thread(target=run, args=job) for job in jobs]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert len(outcome) == 3 and not any(t.is_alive() for t in threads)  # no deadlock
    assert outcome["logout"] == "ok" and outcome["change"] in ("ok", "FORBIDDEN")
    assert live_sessions(conn, user.id) == 0 or outcome["reset"] != "ok"
    assert one(conn, "SELECT password_hash FROM `user` WHERE id = %s", (user.id,))["password_hash"]


def test_a_password_change_a_cli_password_a_rename_and_deactivation_kill_tokens(conn):
    boss = admin(conn)
    for action in (
        lambda u: accounts.set_password(conn, u.id, OTHER),
        lambda u: account_flows.rename_user(conn, u.username, "renamed-" + u.username),
        lambda u: accounts.set_active(conn, u.id, False),
        lambda u: accounts.update_user(conn, u.id, password=OTHER, current_password=PASSWORD, actor=actor(boss)),
        lambda u: accounts.update_user(conn, u.id, username="r" + u.username, current_password=PASSWORD,
                                       actor=actor(boss)),
    ):
        user = accounts.create_user(conn, f"u{id(action)}@example.com", "user", PASSWORD)
        account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
        assert tokens(conn, user.id) == 1
        action(user)
        assert tokens(conn, user.id) == 0


# --- bulk role and the last admin ------------------------------------------------------------------

def test_bulk_role_reports_each_id_and_revokes_the_changed_ones(conn, audit):
    boss = admin(conn)
    a = accounts.create_user(conn, "a@example.com", "user", PASSWORD)
    sessions.create_session(conn, a)
    accounts.create_role(conn, "support", "Support")
    results = account_flows.bulk_set_role(conn, [a.id, boss.id, 99999], "support", actor=actor(boss))
    assert results == [{"id": a.id, "status": "changed"},
                       {"id": boss.id, "status": "skipped", "code": "SELF_CHANGE"},
                       {"id": 99999, "status": "skipped", "code": "USER_NOT_FOUND"}]
    assert accounts.get_user(conn, a.id).role == "support" and live_sessions(conn, a.id) == 0
    assert {"event": "roles_bulk_assigned", "user_id": None, "actor_user_id": boss.id, "user_ids": [a.id]} in audit


def test_bulk_role_refusals(conn):
    boss = admin(conn)
    accounts.create_role(conn, "support", "Support")
    accounts.set_role_grants(conn, "support", tools=[], operations=["admin.users.edit"])
    helper = accounts.create_user(conn, "helper@example.com", "support", PASSWORD)
    other_admin = admin(conn, "other@example.com")
    plain = accounts.create_user(conn, "plain@example.com", "user", PASSWORD)
    assert account_flows.bulk_set_role(conn, [plain.id], "nope", actor=actor(boss)) == [
        {"id": plain.id, "status": "skipped", "code": "ROLE_UNKNOWN"}]
    assert account_flows.bulk_set_role(conn, [other_admin.id, plain.id], "support", actor=actor(helper)) == [
        {"id": other_admin.id, "status": "skipped", "code": "FORBIDDEN"},
        {"id": plain.id, "status": "changed"}]
    assert account_flows.bulk_set_role(conn, [helper.id], "admin", actor=actor(helper))[0]["code"] == "SELF_CHANGE"
    for ids in ([], list(range(1, 202))):
        with pytest.raises(AccessError) as caught:
            account_flows.bulk_set_role(conn, ids, "user", actor=actor(boss))
        assert caught.value.code == "INVALID_REQUEST"


def test_a_pending_admin_does_not_count_so_the_last_usable_admin_stays(conn):
    boss = admin(conn)
    pending, _ = invited(conn, "padmin@example.com", "admin", boss=boss)
    # the sole usable admin cannot demote or deactivate itself, even with a pending admin
    for call in (lambda: accounts.set_role(conn, boss.id, "user"), lambda: accounts.set_active(conn, boss.id, False),
                 lambda: accounts.update_user(conn, boss.id, role="user", actor=actor(boss))):
        with pytest.raises(AccessError) as caught:
            call()
        assert caught.value.code == "LAST_ADMIN"
    # a pending admin is the actor: it demotes nobody to zero
    assert account_flows.bulk_set_role(conn, [boss.id], "user", actor=actor(pending)) == [
        {"id": boss.id, "status": "skipped", "code": "LAST_ADMIN"}]
    assert accounts.get_user(conn, boss.id).role == "admin"


def test_two_usable_admins_can_demote_one_but_not_both(conn):
    first, second = admin(conn, "one@example.com"), admin(conn, "two@example.com")
    accounts.set_role(conn, first.id, "user")
    with pytest.raises(AccessError) as caught:
        accounts.set_role(conn, second.id, "user")
    assert caught.value.code == "LAST_ADMIN"


def test_admins_updating_each_other_at_once_do_not_deadlock(conn):
    first, second = admin(conn, "one@example.com"), admin(conn, "two@example.com")
    accounts.create_role(conn, "support", "Support")
    errors = []

    def work(me, other):
        c = _test_connection(autocommit=True)
        try:
            for _ in range(25):
                for role in ("support", "admin"):
                    try:
                        accounts.update_user(c, other.id, role=role, actor=actor(me))
                        accounts.update_user(c, me.id, active=True, actor=(me.id, "admin"))
                    except AccessError:
                        pass  # a refusal is fine; a lock wait timeout or a deadlock is not
        except pymysql.err.OperationalError as exc:
            errors.append(exc.args[0])
        finally:
            c.close()

    threads = [threading.Thread(target=work, args=(first, second)), threading.Thread(target=work, args=(second, first))]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert errors == [] and not any(t.is_alive() for t in threads)


# --- rename ----------------------------------------------------------------------------------------

def test_rename_changes_the_login_and_ends_sessions(conn):
    user = accounts.create_user(conn, "admin", "user", PASSWORD)
    sessions.create_session(conn, user)
    account_flows.rename_user(conn, "admin", "admin@example.com")
    assert accounts.get_user_by_username(conn, "admin@example.com").id == user.id
    assert live_sessions(conn, user.id) == 0
    assert accounts.authenticate(conn, "admin@example.com", PASSWORD) is not None


@pytest.mark.parametrize("new", ["plain", "a@@b.com", "a b@c.com", "A@b.com"])
def test_rename_needs_one_mailbox(conn, new):
    accounts.create_user(conn, "admin", "user", PASSWORD)
    with pytest.raises(AccessError) as caught:
        account_flows.rename_user(conn, "admin", new)
    assert caught.value.code == "USERNAME_INVALID"


def test_rename_refuses_a_taken_or_missing_name(conn):
    accounts.create_user(conn, "admin", "user", PASSWORD)
    accounts.create_user(conn, "b@example.com", "user", PASSWORD)
    for old, new, code in (("admin", "b@example.com", "USERNAME_TAKEN"), ("ghost", "g@example.com", "USER_NOT_FOUND")):
        with pytest.raises(AccessError) as caught:
            account_flows.rename_user(conn, old, new)
        assert caught.value.code == code


# --- an admin edits another user (D-ACCOUNT-6) -------------------------------------------------------

@pytest.mark.parametrize(("field", "login", "event"), [
    ({"username": "robert@example.com"}, ("robert@example.com", PASSWORD), "user_renamed"),
    ({"password": OTHER}, ("bob@example.com", OTHER), "password_set_by_admin"),
])
def test_an_admin_renames_or_sets_a_password_with_their_own_password(conn, audit, field, login, event):
    boss = admin(conn)
    mine, _ = sessions.create_session(conn, boss)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    sessions.create_session(conn, user)
    account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
    link = last_token("bob@example.com")
    audit.clear()
    signed_out, edited = account_flows.edit_user(conn, user.id, actor=(boss.id, "admin", mine.id),
                                                 current_password=PASSWORD, **field)
    assert signed_out is True and edited.username == login[0]
    assert accounts.authenticate(conn, *login) is not None
    assert live_sessions(conn, user.id) == 0 and tokens(conn, user.id) == 0
    assert live_sessions(conn, boss.id) == 1  # the admin's own session stays
    with pytest.raises(AccessError):
        account_flows.confirm_reset(conn, link, "a third long password")
    assert audit == [{"event": event, "user_id": user.id, "actor_user_id": boss.id}]


def test_a_password_set_on_a_pending_invite_ends_the_invite_link(conn):
    boss = admin(conn)
    user, token = invited(conn, boss=boss)
    account_flows.edit_user(conn, user.id, actor=actor(boss), password=OTHER, current_password=PASSWORD)
    assert accounts.authenticate(conn, "new@example.com", OTHER) is not None
    assert tokens(conn, user.id) == 0
    with pytest.raises(AccessError) as caught:
        account_flows.accept_invite(conn, token, PASSWORD)
    assert caught.value.code == "TOKEN_INVALID"


def test_both_at_once_write_two_audit_lines(conn, audit):
    boss = admin(conn)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    account_flows.edit_user(conn, user.id, actor=actor(boss), username="robert@example.com", password=OTHER,
                            current_password=PASSWORD)
    assert accounts.authenticate(conn, "robert@example.com", OTHER) is not None
    assert [e["event"] for e in audit] == ["user_renamed", "password_set_by_admin"]


@pytest.mark.parametrize(("field", "given", "code"), [
    ({"username": "legacy"}, None, "PASSWORD_WRONG"),
    ({"username": "legacy"}, "wrong password", "PASSWORD_WRONG"),
    ({"password": "short"}, None, "PASSWORD_WRONG"),
    ({"password": "short"}, "wrong password", "PASSWORD_WRONG"),
])
def test_the_new_values_are_judged_only_after_the_admin_is_confirmed(conn, field, given, code):
    boss = admin(conn)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    with pytest.raises(AccessError) as caught:
        account_flows.edit_user(conn, user.id, actor=actor(boss), current_password=given, **field)
    assert caught.value.code == code


@pytest.mark.parametrize("given", [None, "", "wrong password", 7])
@pytest.mark.parametrize("field", [{"username": "robert@example.com"}, {"password": OTHER}])
def test_a_missing_or_wrong_own_password_changes_nothing(conn, audit, given, field):
    boss = admin(conn)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    sessions.create_session(conn, user)
    with pytest.raises(AccessError) as caught:
        account_flows.edit_user(conn, user.id, actor=actor(boss), current_password=given, **field)
    assert caught.value.code == "PASSWORD_WRONG"
    assert accounts.authenticate(conn, "bob@example.com", PASSWORD) is not None
    assert live_sessions(conn, user.id) == 1 and audit == []


def test_a_wrong_own_password_on_a_role_change_is_refused_too(conn):
    boss = admin(conn)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    with pytest.raises(AccessError) as caught:
        account_flows.edit_user(conn, user.id, actor=actor(boss), role="admin", current_password="wrong password")
    assert caught.value.code == "PASSWORD_WRONG" and accounts.get_user(conn, user.id).role == "user"


def test_the_own_account_is_edited_on_the_profile_page(conn):
    boss = admin(conn)
    for field in ({"username": "boss@example.com"}, {"password": OTHER}):
        with pytest.raises(AccessError) as caught:
            account_flows.edit_user(conn, boss.id, actor=actor(boss), current_password=PASSWORD, **field)
        assert caught.value.code == "SELF_EDIT"
    assert accounts.authenticate(conn, ROOT, PASSWORD) is not None


def test_only_an_admin_renames_or_sets_a_password(conn):
    admin(conn)
    accounts.create_role(conn, "support", "Support")
    accounts.set_role_grants(conn, "support", tools=[], operations=["admin.users.edit"])
    editor = accounts.create_user(conn, "ed@example.com", "support", PASSWORD)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    # The same editor may change a role it may give: only the name and the password are admin-only.
    account_flows.edit_user(conn, user.id, actor=actor(editor), role="support")
    assert accounts.get_user(conn, user.id).role == "support"
    for field in ({"username": "robert@example.com"}, {"password": OTHER}, {"username": "legacy"}):
        with pytest.raises(AccessError) as caught:
            account_flows.edit_user(conn, user.id, actor=actor(editor), current_password=PASSWORD, **field)
        assert caught.value.code == "FORBIDDEN"
    assert accounts.authenticate(conn, "bob@example.com", PASSWORD) is not None


def test_an_edit_is_all_or_nothing(conn, audit):
    boss = admin(conn)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    sessions.create_session(conn, user)
    with pytest.raises(AccessError) as caught:  # a valid rename and password, then an unknown role
        account_flows.edit_user(conn, user.id, actor=actor(boss), username="robert@example.com", password=OTHER,
                                role="nope", current_password=PASSWORD)
    assert caught.value.code == "ROLE_UNKNOWN"
    assert accounts.authenticate(conn, "bob@example.com", PASSWORD) is not None
    assert live_sessions(conn, user.id) == 1 and audit == []


@pytest.mark.parametrize(("new", "code"), [("ann@example.com", "USERNAME_TAKEN"), ("plain", "USERNAME_INVALID"),
                                           ("A@example.com", "USERNAME_INVALID")])
def test_a_rename_refuses_a_taken_or_bad_name(conn, new, code):
    boss = admin(conn)
    accounts.create_user(conn, "ann@example.com", "user", PASSWORD)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    with pytest.raises(AccessError) as caught:
        account_flows.edit_user(conn, user.id, actor=actor(boss), username=new, current_password=PASSWORD)
    assert caught.value.code == code


def test_a_rename_ends_the_links_mailed_to_the_old_name(conn):
    boss = admin(conn)
    user, token = invited(conn, boss=boss)
    _, edited = account_flows.edit_user(conn, user.id, actor=actor(boss), username="other@example.com",
                                        current_password=PASSWORD)
    assert edited.invite_status == "expired"  # as the Users list says: pending, its link ended
    with pytest.raises(AccessError):
        account_flows.accept_invite(conn, token, PASSWORD)


def test_the_same_name_is_no_change_in_the_panel_and_a_revocation_in_the_cli(conn, audit):
    boss = admin(conn)
    user = accounts.create_user(conn, "bob@example.com", "user", PASSWORD)
    sessions.create_session(conn, user)
    account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
    audit.clear()
    assert account_flows.edit_user(conn, user.id, actor=actor(boss), username="bob@example.com",
                                   current_password=PASSWORD)[0] is False
    assert live_sessions(conn, user.id) == 1 and tokens(conn, user.id) == 1 and audit == []
    account_flows.rename_user(conn, "bob@example.com", "bob@example.com")
    assert live_sessions(conn, user.id) == 0 and tokens(conn, user.id) == 0
    assert audit == [{"event": "user_renamed", "user_id": user.id, "actor_user_id": None}]


# --- the log -----------------------------------------------------------------------------------------

def test_the_audit_lines_hold_no_address_token_or_password(conn, audit):
    boss = admin(conn)
    user, token = invited(conn, boss=boss)
    account_flows.accept_invite(conn, token, PASSWORD)
    FakeSMTP.log.clear()
    account_flows.request_reset(conn, "new@example.com", panel_origin=ORIGIN)
    account_flows.confirm_reset(conn, last_token("new@example.com"), OTHER)
    text = json.dumps(audit)
    assert {e["event"] for e in audit} == {"invite_sent", "invite_accepted", "password_reset_requested",
                                           "password_reset_done"}
    assert all(set(e) == {"event", "user_id", "actor_user_id"} for e in audit)
    assert not any(secret in text for secret in ("@", token, PASSWORD, OTHER))
    assert user.id in {e["user_id"] for e in audit}


# --- review round 1 ------------------------------------------------------------------------------------

def test_a_rename_between_the_lookup_and_the_lock_mails_nobody(conn, monkeypatch):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    real = account_flows._lock_users

    def lock_after_a_rename(cur, where, params):
        monkeypatch.setattr(account_flows, "_lock_users", real)  # the rename takes its own lock
        other = _test_connection(autocommit=True)
        try:
            account_flows.rename_user(other, "alice@example.com", "alice2@example.com")
        finally:
            other.close()
        return real(cur, where, params)

    monkeypatch.setattr(account_flows, "_lock_users", lock_after_a_rename)
    assert account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN) is False
    assert tokens(conn, user.id) == 0 and sent() == []


def test_a_logout_waits_for_a_password_change_that_holds_the_user_lock(conn, monkeypatch):
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    here, _ = sessions.create_session(conn, user)
    real = accounts.verify_password
    seen = {}

    def verify_then_race_a_logout(*args):
        def logout():
            other = _test_connection(autocommit=True)
            try:
                sessions.revoke_session(other, here.id)
            finally:
                other.close()
                seen["done"].set()

        seen["done"] = threading.Event()
        seen["thread"] = threading.Thread(target=logout)
        seen["thread"].start()
        seen["early"] = seen["done"].wait(1.0)  # the change still holds the lock: the logout must wait
        return real(*args)

    monkeypatch.setattr(accounts, "verify_password", verify_then_race_a_logout)
    account_flows.change_password(conn, user.id, here.id, PASSWORD, OTHER)
    seen["thread"].join(20)
    assert seen["early"] is False
    assert accounts.authenticate(conn, "alice@example.com", OTHER) is not None
    assert live_sessions(conn, user.id) == 0


def test_a_stored_name_that_is_no_mailbox_is_refused_before_any_token_changes(conn):
    boss = admin(conn)
    legacy = accounts.create_user(conn, "legacy-name", "user", PASSWORD)
    pending = accounts.create_user(conn, "pending-name", "user", None)
    with conn.cursor() as cur:
        cur.execute("UPDATE `user` SET invited_at = NOW() WHERE id = %s", (pending.id,))
        for uid, kind in ((legacy.id, "reset"), (pending.id, "invite")):
            cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
                        " VALUES (%s, %s, %s, NOW() + INTERVAL 1 HOUR)", (uid, kind, token_hash(f"old-{uid}")))
    for call in (lambda: account_flows.send_reset(conn, legacy.id, actor=actor(boss), panel_origin=ORIGIN),
                 lambda: account_flows.resend(conn, pending.id, actor=actor(boss), panel_origin=ORIGIN)):
        with pytest.raises(AccessError) as caught:
            call()
        assert caught.value.code == "USERNAME_INVALID"
    for uid in (legacy.id, pending.id):
        row = one(conn, "SELECT token_hash, used_at FROM account_token WHERE user_id = %s", (uid,))
        assert row == {"token_hash": token_hash(f"old-{uid}"), "used_at": None}
    assert sent() == []


@pytest.mark.parametrize("flow", ["resend", "send_reset"])
def test_a_full_mail_queue_leaves_the_previous_token_intact(conn, monkeypatch, flow):
    boss = admin(conn)
    if flow == "resend":
        user, token = invited(conn, boss=boss)
        call = lambda: account_flows.resend(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)  # noqa: E731
        redeem = lambda: account_flows.accept_invite(conn, token, PASSWORD)  # noqa: E731
    else:
        user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
        account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
        token = last_token("alice@example.com")
        call = lambda: account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)  # noqa: E731
        redeem = lambda: account_flows.confirm_reset(conn, token, PASSWORD)  # noqa: E731
    before = one(conn, "SELECT id, token_hash FROM account_token WHERE user_id = %s", (user.id,))
    monkeypatch.setattr(mail, "reserve", lambda: None)
    with pytest.raises(AccessError) as caught:
        call()
    assert caught.value.code == "MAIL_BUSY"
    assert one(conn, "SELECT id, token_hash FROM account_token WHERE user_id = %s", (user.id,)) == before
    redeem()  # the old link still works


@pytest.mark.parametrize("kind", ["reset", "invite"])
def test_an_unknown_spent_or_expired_token_is_refused_before_the_password_is_hashed(conn, monkeypatch, kind):
    monkeypatch.setattr(account_flows, "_hash", lambda password: pytest.fail("scrypt ran"))
    redeem = account_flows.confirm_reset if kind == "reset" else account_flows.accept_invite
    with pytest.raises(AccessError) as caught:
        redeem(conn, "U" * 43, PASSWORD)
    assert caught.value.code == "TOKEN_INVALID"
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    mine = "V" * 42 + kind[0]
    for sql in ("used_at = NOW()", "expires_at = NOW() - INTERVAL 1 SECOND"):
        with conn.cursor() as cur:
            cur.execute("DELETE FROM account_token WHERE user_id = %s", (user.id,))
            cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at, used_at)"
                        " VALUES (%s, %s, %s, NOW() + INTERVAL 1 HOUR, NULL)", (user.id, kind, token_hash(mine)))
            cur.execute(f"UPDATE account_token SET {sql} WHERE user_id = %s", (user.id,))
        with pytest.raises(AccessError) as caught:
            redeem(conn, mine, PASSWORD)
        assert caught.value.code == "TOKEN_INVALID"


def test_bulk_role_does_not_report_or_log_an_unchanged_role(conn, audit):
    boss = admin(conn)
    same = accounts.create_user(conn, "same@example.com", "user", PASSWORD)
    sessions.create_session(conn, same)
    results = account_flows.bulk_set_role(conn, [same.id], "user", actor=actor(boss))
    assert results == [{"id": same.id, "status": "skipped", "code": "ROLE_UNCHANGED"}]
    assert live_sessions(conn, same.id) == 1  # nothing was revoked
    assert not [e for e in audit if e["event"] == "roles_bulk_assigned"]


def test_bulk_role_writes_in_a_fixed_number_of_statements(conn):
    boss = admin(conn)
    accounts.create_role(conn, "support", "Support")
    users = [accounts.create_user(conn, f"u{i}@example.com", "user", PASSWORD) for i in range(40)]

    def updates() -> int:
        return int(one(conn, "SHOW SESSION STATUS LIKE 'Com_update'")["Value"])

    start = updates()
    results = account_flows.bulk_set_role(conn, [u.id for u in users], "support", actor=actor(boss))
    assert all(r["status"] == "changed" for r in results)
    assert updates() - start <= 3


# --- review round 2 ------------------------------------------------------------------------------------

class _BrokenConnection:
    def cursor(self):
        raise pymysql.err.OperationalError(2013, "lost connection")


def _config_row(conn, path, value, encrypted=0):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO core_config_data (scope, scope_id, path, value, encrypted)"
                    " VALUES ('default', 0, %s, %s, %s)", (path, value, encrypted))


@pytest.fixture
def real_setup(monkeypatch, conn):
    monkeypatch.setattr(mail, "account_setup", REAL_ACCOUNT_SETUP)
    for key in [k for k in __import__("os").environ if k.startswith("CONFIG__CORE__")]:
        monkeypatch.delenv(key)
    yield
    with conn.cursor() as cur:
        cur.execute("DELETE FROM core_config_data WHERE path LIKE 'core/%'")


def test_an_undecryptable_stored_smtp_password_fails_closed_and_keeps_the_old_token(conn, real_setup):
    boss = admin(conn)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at) SELECT id, 'invite',"
                    " %s, NOW() + INTERVAL 1 HOUR FROM `user` WHERE id = %s", (token_hash("K" * 43), boss.id))
    pending = accounts.create_user(conn, "p@example.com", "user", None)
    with conn.cursor() as cur:
        cur.execute("UPDATE `user` SET invited_at = NOW() WHERE id = %s", (pending.id,))
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
                    " VALUES (%s, 'invite', %s, NOW() + INTERVAL 1 HOUR)", (pending.id, token_hash("O" * 43)))
    _config_row(conn, "core/smtp_host", "smtp.example.com")
    _config_row(conn, "core/public_url", BASE)
    _config_row(conn, "core/smtp_pass", "not-a-valid-ciphertext", encrypted=1)
    for call in (lambda: account_flows.resend(conn, pending.id, actor=actor(boss), panel_origin=ORIGIN),
                 lambda: account_flows.invite(conn, "new@example.com", "user", None, actor=actor(boss),
                                              panel_origin=ORIGIN),
                 lambda: account_flows.request_reset(conn, boss.username, panel_origin=ORIGIN)):
        try:
            outcome = call()
        except AccessError as exc:
            outcome = exc.code
        assert outcome in ("MAIL_NOT_CONFIGURED", False)
    assert one(conn, "SELECT token_hash, used_at FROM account_token WHERE user_id = %s", (pending.id,)) == {
        "token_hash": token_hash("O" * 43), "used_at": None}
    assert accounts.get_user_by_username(conn, "new@example.com") is None
    assert sent() == []


def test_a_failing_config_query_is_not_replaced_by_a_lenient_fallback(conn, real_setup, monkeypatch):
    # A complete, valid relay and public URL in the environment: a lenient read would succeed on them.
    monkeypatch.setenv("CONFIG__CORE__SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("CONFIG__CORE__SMTP_FROM", "noreply@example.com")
    monkeypatch.setenv("CONFIG__CORE__PUBLIC_URL", BASE)
    assert mail.account_setup(conn, ORIGIN) is not None
    with pytest.raises(pymysql.err.OperationalError):
        mail.account_setup(_BrokenConnection(), ORIGIN)
    with pytest.raises(AccessError) as caught:
        account_flows._setup(_BrokenConnection(), ORIGIN)
    assert caught.value.code == "MAIL_NOT_CONFIGURED"


def test_a_port_out_of_range_refuses_a_resend_and_keeps_the_previous_token(conn, real_setup):
    boss = admin(conn)
    pending = accounts.create_user(conn, "p@example.com", "user", None)
    with conn.cursor() as cur:
        cur.execute("UPDATE `user` SET invited_at = NOW() WHERE id = %s", (pending.id,))
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
                    " VALUES (%s, 'invite', %s, NOW() + INTERVAL 1 HOUR)", (pending.id, token_hash("P" * 43)))
    _config_row(conn, "core/smtp_from", "noreply@example.com")  # valid, so only the port can refuse
    _config_row(conn, "core/smtp_host", "smtp.example.com")
    _config_row(conn, "core/smtp_port", "65536")
    _config_row(conn, "core/public_url", BASE)
    with pytest.raises(AccessError) as caught:
        account_flows.resend(conn, pending.id, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "MAIL_NOT_CONFIGURED"
    assert one(conn, "SELECT token_hash, used_at FROM account_token WHERE user_id = %s", (pending.id,)) == {
        "token_hash": token_hash("P" * 43), "used_at": None}


@pytest.mark.parametrize("flow", ["invite", "resend", "revoke", "send_reset", "bulk_set_role", "update_user"])
def test_a_write_whose_session_was_revoked_after_authentication_is_refused(conn, flow):
    boss = admin(conn)
    session, _ = sessions.create_session(conn, boss)
    stale = (boss.id, "admin", session.id)
    other = accounts.create_user(conn, "other@example.com", "user", PASSWORD)
    pending, _ = invited(conn, "pend@example.com", boss=boss)
    accounts.create_role(conn, "support", "Support")
    calls = {
        "invite": lambda a: account_flows.invite(conn, "x@example.com", "user", None, actor=a, panel_origin=ORIGIN),
        "resend": lambda a: account_flows.resend(conn, pending.id, actor=a, panel_origin=ORIGIN),
        "revoke": lambda a: account_flows.revoke(conn, pending.id, actor=a),
        "send_reset": lambda a: account_flows.send_reset(conn, other.id, actor=a, panel_origin=ORIGIN),
        "bulk_set_role": lambda a: account_flows.bulk_set_role(conn, [other.id], "support", actor=a),
        "update_user": lambda a: accounts.update_user(conn, other.id, role="support", actor=a),
    }
    # The request passed the listener; then a password reset ended every session of the account.
    account_flows.send_reset(conn, boss.id, actor=None, panel_origin=ORIGIN)
    account_flows.confirm_reset(conn, last_token(boss.username), OTHER)
    assert live_sessions(conn, boss.id) == 0
    with pytest.raises(AccessError) as caught:
        calls[flow](stale)
    assert caught.value.code == "FORBIDDEN"
    assert accounts.get_user(conn, other.id).role == "user" and accounts.get_user(conn, pending.id) is not None
    assert accounts.get_user_by_username(conn, "x@example.com") is None


def test_a_write_with_a_live_session_still_works(conn):
    boss = admin(conn)
    session, _ = sessions.create_session(conn, boss)
    user = account_flows.invite(conn, "x@example.com", "user", None, actor=(boss.id, "admin", session.id),
                                panel_origin=ORIGIN)
    assert user.invite_status == "open"


def test_a_role_deleted_before_the_batch_update_changes_nothing_and_answers_role_unknown(conn, monkeypatch):
    boss = admin(conn)
    accounts.create_role(conn, "support", "Support")
    users = [accounts.create_user(conn, f"u{i}@example.com", "user", PASSWORD) for i in range(3)]
    sessions.create_session(conn, users[0])
    real = account_flows._check_role

    def check_then_delete(cur, role):
        real(cur, role)
        other = _test_connection(autocommit=True)
        try:
            with other.cursor() as c:
                c.execute("DELETE FROM role WHERE code = 'support'")
        finally:
            other.close()

    monkeypatch.setattr(account_flows, "_check_role", check_then_delete)
    ids = [u.id for u in users] + [boss.id]
    results = account_flows.bulk_set_role(conn, ids, "support", actor=actor(boss))
    assert results == [{"id": u.id, "status": "skipped", "code": "ROLE_UNKNOWN"} for u in users] + [
        {"id": boss.id, "status": "skipped", "code": "SELF_CHANGE"}]
    assert {accounts.get_user(conn, u.id).role for u in users} == {"user"}
    assert live_sessions(conn, users[0].id) == 1


# --- review round 3: the leaf is rechecked under the actor lock ------------------------------------------

def _support(conn, *leaves):
    accounts.create_role(conn, "helper", "Helper")
    accounts.set_role_grants(conn, "helper", tools=[], operations=list(leaves))
    user = accounts.create_user(conn, "helper@example.com", "helper", PASSWORD)
    session, _ = sessions.create_session(conn, user)
    return user, (user.id, "helper", session.id)


LEAF_WRITES = {
    "invite": ("admin.users.invite", lambda c, a, t: account_flows.invite(
        c, "x@example.com", "user", None, actor=a, panel_origin=ORIGIN)),
    "resend": ("admin.users.invite", lambda c, a, t: account_flows.resend(
        c, t["pending"], actor=a, panel_origin=ORIGIN)),
    "revoke": ("admin.users.invite", lambda c, a, t: account_flows.revoke(c, t["pending"], actor=a)),
    "send_reset": ("admin.users.edit", lambda c, a, t: account_flows.send_reset(
        c, t["other"], actor=a, panel_origin=ORIGIN)),
    "bulk_set_role": ("admin.users.edit", lambda c, a, t: account_flows.bulk_set_role(
        c, [t["other"]], "helper", actor=a)),
    "update_user": ("admin.users.edit", lambda c, a, t: accounts.update_user(c, t["other"], role="helper", actor=a)),
    "create_user": ("admin.users.create", lambda c, a, t: accounts.create_user(
        c, "made@example.com", "user", PASSWORD, actor=a)),
    "create_role": ("admin.roles.create", lambda c, a, t: accounts.create_role(c, "newrole", "New", actor=a)),
    "rename_role": ("admin.roles.edit", lambda c, a, t: accounts.rename_role(c, "helper", "Renamed", actor=a)),
    "delete_role": ("admin.roles.delete", lambda c, a, t: accounts.delete_role(c, "helper", actor=a)),
    "set_role_grants": ("admin.roles.edit", lambda c, a, t: accounts.set_role_grants(
        c, "user", tools=[], operations=[], actor=a)),  # a no-op that needs no grant, so only the leaf can refuse it
    "write_config": ("admin.config.edit", lambda c, a, t: __import__("agento.framework.config_write", fromlist=["x"])
                     .write_config(c, "core/timezone", "UTC", scope="default", scope_id=0, actor=a)),
    "delete_config": ("admin.config.edit", lambda c, a, t: __import__("agento.framework.admin.data", fromlist=["x"])
                      .delete_config_override(c, "core/timezone", "default", 0, actor=a)),
}


@pytest.mark.parametrize("name", sorted(LEAF_WRITES))
def test_a_write_whose_leaf_was_revoked_after_authentication_is_refused(conn, name):
    leaf, write = LEAF_WRITES[name]
    boss = admin(conn)
    pending, _ = invited(conn, "pend@example.com", boss=boss)
    other = accounts.create_user(conn, "other@example.com", "user", PASSWORD)
    _, stale = _support(conn, leaf)
    targets = {"pending": pending.id, "other": other.id}
    # the listener saw the leaf; then an admin removed it
    accounts.set_role_grants(conn, "helper", tools=[], operations=[], actor=actor(boss))
    with pytest.raises((AccessError, __import__("agento.framework.config_write", fromlist=["x"]).ConfigWriteError)) as c:
        write(conn, stale, targets)
    assert c.value.code == "FORBIDDEN"
    assert accounts.get_user(conn, other.id).role == "user" and accounts.get_user(conn, pending.id) is not None
    assert accounts.get_user_by_username(conn, "x@example.com") is None


@pytest.mark.parametrize("name", ["invite", "resend", "send_reset", "bulk_set_role", "update_user", "create_user",
                                  "create_role", "set_role_grants", "rename_role"])
def test_a_write_whose_leaf_is_still_held_works(conn, name):
    leaf, write = LEAF_WRITES[name]
    boss = admin(conn)
    pending, _ = invited(conn, "pend@example.com", boss=boss)
    other = accounts.create_user(conn, "other@example.com", "user", PASSWORD)
    _, live = _support(conn, leaf)
    write(conn, live, {"pending": pending.id, "other": other.id})


# --- review round 4 ----------------------------------------------------------------------------------

def _roles(conn):
    accounts.create_role(conn, "rich", "Rich")
    accounts.set_role_grants(conn, "rich", tools=[], operations=["admin.users", "admin.roles", "admin.config"])
    accounts.create_role(conn, "equal", "Equal")
    accounts.set_role_grants(conn, "equal", tools=[], operations=["admin.users.invite", "admin.users.edit",
                                                                  "admin.users.create"])
    accounts.create_role(conn, "poor", "Poor")
    accounts.set_role_grants(conn, "poor", tools=[], operations=["admin.users.invite"])
    accounts.create_role(conn, "delegate", "Delegate")
    accounts.set_role_grants(conn, "delegate", tools=[], operations=["admin.users.invite", "admin.users.edit",
                                                                     "admin.users.create"])
    return accounts.create_user(conn, "d@example.com", "delegate", PASSWORD)


def test_a_delegated_actor_gives_no_role_that_holds_more_than_it_holds(conn):
    boss = admin(conn)
    delegate = _roles(conn)
    victim = accounts.create_user(conn, "v@example.com", "user", PASSWORD)
    me = actor(delegate)
    paths = {
        "invite": lambda r: account_flows.invite(conn, "n@example.com", r, None, actor=me, panel_origin=ORIGIN),
        "create": lambda r: accounts.create_user(conn, "c@example.com", r, PASSWORD, actor=me),
        "update": lambda r: accounts.update_user(conn, victim.id, role=r, actor=me),
        "bulk": lambda r: account_flows.bulk_set_role(conn, [victim.id], r, actor=me)[0],
    }
    for name, call in paths.items():
        if name == "bulk":
            assert call("rich") == {"id": victim.id, "status": "skipped", "code": "FORBIDDEN"}
            assert call("admin")["code"] == "FORBIDDEN"
            continue
        for role in ("rich", "admin"):
            with pytest.raises(AccessError) as caught:
                call(role)
            assert caught.value.code == "FORBIDDEN", (name, role)
    assert accounts.get_user(conn, victim.id).role == "user"
    assert accounts.get_user_by_username(conn, "n@example.com") is None
    assert accounts.get_user_by_username(conn, "c@example.com") is None
    # equal or fewer leaves, and the admin, are fine
    account_flows.invite(conn, "n@example.com", "equal", None, actor=me, panel_origin=ORIGIN)
    accounts.create_user(conn, "c@example.com", "poor", PASSWORD, actor=me)
    accounts.update_user(conn, victim.id, role="equal", actor=me)
    assert account_flows.bulk_set_role(conn, [victim.id], "poor", actor=me)[0]["status"] == "changed"
    accounts.update_user(conn, victim.id, role="rich", actor=actor(boss))


# --- the strict mail path reads config.json strictly, and a stored port 0 is refused ----------------

def _fake_core_manifest(tmp_path, monkeypatch, config_json):
    """The real ``core`` manifest, with its ``config.json`` swapped for ``config_json``."""
    import dataclasses

    from agento.framework.mail import _enabled_modules

    root = tmp_path / "core"
    root.mkdir()
    if config_json is not None:
        (root / "config.json").write_text(config_json)
    mods = [dataclasses.replace(m, path=root) if m.name == "core" else m for m in _enabled_modules()]
    monkeypatch.setattr(mail, "_enabled_modules", lambda: mods)


def _pending_with_token(conn, mark="M"):
    pending = accounts.create_user(conn, "p@example.com", "user", None)
    with conn.cursor() as cur:
        cur.execute("UPDATE `user` SET invited_at = NOW() WHERE id = %s", (pending.id,))
        cur.execute("INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
                    " VALUES (%s, 'invite', %s, NOW() + INTERVAL 1 HOUR)", (pending.id, token_hash(mark * 43)))
    return pending


def test_a_malformed_core_config_json_fails_closed_before_a_token_changes(conn, real_setup, monkeypatch, tmp_path):
    boss = admin(conn)
    pending = _pending_with_token(conn)
    _config_row(conn, "core/public_url", BASE)
    monkeypatch.setenv("CONFIG__APP_MONITOR__ALERTS__SMTP_HOST", "legacy.example.com")  # a valid legacy relay
    _fake_core_manifest(tmp_path, monkeypatch, "{not json")
    with pytest.raises(ValueError):
        mail.account_setup(conn, ORIGIN)
    with pytest.raises(AccessError) as caught:
        account_flows.resend(conn, pending.id, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "MAIL_NOT_CONFIGURED"
    assert one(conn, "SELECT token_hash FROM account_token WHERE user_id = %s", (pending.id,))["token_hash"] == \
        token_hash("M" * 43)


def test_an_absent_core_config_json_is_no_defaults_not_an_error(conn, real_setup, monkeypatch, tmp_path):
    _config_row(conn, "core/public_url", BASE)
    monkeypatch.setenv("CONFIG__APP_MONITOR__ALERTS__SMTP_HOST", "legacy.example.com")
    monkeypatch.setenv("CONFIG__APP_MONITOR__ALERTS__SMTP_FROM", "alerts@example.com")
    _fake_core_manifest(tmp_path, monkeypatch, None)
    setup = mail.account_setup(conn, ORIGIN)
    assert setup is not None and setup[0].host == "legacy.example.com" and setup[0].legacy


def test_a_stored_port_zero_refuses_a_resend_and_keeps_the_token(conn, real_setup):
    boss = admin(conn)
    pending = _pending_with_token(conn, "Z")
    _config_row(conn, "core/smtp_from", "noreply@example.com")  # valid, so only the port can refuse
    _config_row(conn, "core/smtp_host", "smtp.example.com")
    _config_row(conn, "core/smtp_port", "0")
    _config_row(conn, "core/public_url", BASE)
    with pytest.raises(AccessError) as caught:
        account_flows.resend(conn, pending.id, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "MAIL_NOT_CONFIGURED"
    assert one(conn, "SELECT token_hash FROM account_token WHERE user_id = %s", (pending.id,))["token_hash"] == \
        token_hash("Z" * 43)


def test_an_absent_port_still_defaults_to_587(conn, real_setup):
    _config_row(conn, "core/smtp_host", "smtp.example.com")
    _config_row(conn, "core/smtp_from", "noreply@example.com")
    _config_row(conn, "core/public_url", BASE)
    assert mail.account_setup(conn, ORIGIN)[0].port == 587


# --- a dependent write is held to the panel's restriction -------------------------------------------

@pytest.fixture
def fake_module(tmp_path, monkeypatch, conn):
    from agento.framework import bootstrap
    from tests.module_writer import write_module

    core, user = tmp_path / "fcore", tmp_path / "fuser"
    user.mkdir()
    write_module(core, "fakedep", system_json={
        "parent": {"type": "select", "options": [{"value": "a"}, {"value": "b"}]},
        "child": {"type": "select", "depends_on": "fakedep/parent", "access": "operator_only",
                  "options": [{"value": "x"}, {"value": "y"}]},
        "plain": {"type": "select", "depends_on": "fakedep/parent", "options": [{"value": "x"}]},
    })
    monkeypatch.setattr(bootstrap, "CORE_MODULES_DIR", str(core))
    monkeypatch.setattr(bootstrap, "USER_MODULES_DIR", str(user))
    yield
    with conn.cursor() as cur:
        cur.execute("DELETE FROM core_config_data WHERE path LIKE 'fakedep/%'")


def test_a_panel_write_that_would_reset_an_operator_only_dependent_is_rolled_back(conn, fake_module):
    from agento.framework.config_write import ConfigWriteError, save_config

    boss = admin(conn)
    with pytest.raises(ConfigWriteError) as caught:
        save_config(conn, "fakedep/parent", "a", scope="default", scope_id=0, allow_secret=False, actor=actor(boss))
    assert caught.value.code == "CONFIG_USE_CLI"
    with conn.cursor() as cur:
        cur.execute("SELECT path FROM core_config_data WHERE path LIKE 'fakedep/%'")
        assert cur.fetchall() == ()  # the parent too: the whole change is rolled back


def test_the_operator_path_may_still_reset_the_dependent(conn, fake_module):
    from agento.framework.config_write import write_config

    _enc, reset = write_config(conn, "fakedep/parent", "a", scope="default", scope_id=0)
    assert {p for p, _v in reset} == {"fakedep/child", "fakedep/plain"}


# --- review round 5: a role conveys more than panel leaves --------------------------------------------

@pytest.fixture
def conveying(conn):
    """Two roles with NO panel leaf: one holds a tool grant on a workspace, one is a miniapp member."""
    from agento.framework.tool_enablement import declared_tool_names as declared_tools

    accounts.create_role(conn, "scoped", "Scoped")
    accounts.create_role(conn, "member", "Member")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO workspace (code, label) VALUES ('r5ws', 'r5ws')")
        ws = cur.lastrowid
        cur.execute("INSERT INTO versioned_artifact (artifact_code, title) VALUES ('r5app', 'r5')")
        cur.execute("INSERT INTO miniapp_member (artifact_code, role) VALUES ('r5app', 'member')")
    accounts.set_role_grants(conn, "scoped", workspace_id=ws, tools=[sorted(declared_tools())[0]], operations=[])
    yield
    with conn.cursor() as cur:
        cur.execute("DELETE FROM versioned_artifact WHERE artifact_code = 'r5app'")
        cur.execute("DELETE FROM role_grant WHERE role = 'scoped'")
        cur.execute("DELETE FROM workspace WHERE id = %s", (ws,))


@pytest.mark.parametrize("role", ["scoped", "member"])
def test_a_delegated_actor_gives_no_role_that_conveys_a_scoped_grant_or_a_miniapp_membership(conn, conveying, role):
    delegate = _roles(conn)
    victim = accounts.create_user(conn, "v@example.com", "user", PASSWORD)
    me = actor(delegate)
    for call in (
        lambda: account_flows.invite(conn, "n@example.com", role, None, actor=me, panel_origin=ORIGIN),
        lambda: accounts.create_user(conn, "c@example.com", role, PASSWORD, actor=me),
        lambda: accounts.update_user(conn, victim.id, role=role, actor=me),
    ):
        with pytest.raises(AccessError) as caught:
            call()
        assert caught.value.code == "FORBIDDEN"
    assert account_flows.bulk_set_role(conn, [victim.id], role, actor=me) == [
        {"id": victim.id, "status": "skipped", "code": "FORBIDDEN"}]
    assert accounts.get_user(conn, victim.id).role == "user"
    assert accounts.get_user_by_username(conn, "n@example.com") is None
    # admin may give them
    boss = admin(conn)
    accounts.update_user(conn, victim.id, role=role, actor=actor(boss))


@pytest.mark.parametrize("field, value, mark", [
    ("smtp_from", "noreply@example.com\r\nBcc: x@example.com", "Y"),
    ("smtp_reply_to", "a@example.com\nBcc: x@example.com", "W"),
    ("smtp_from", "not a mailbox", "V"),
    ("smtp_from", "Name\u2028x <noreply@example.com>", "T"),
    ("smtp_from", "Name\u2029 <noreply@example.com>", "S"),
    ("smtp_reply_to", "Name\u2029 <a@example.com>", "R"),
])
def test_a_bad_sender_header_refuses_a_resend_and_keeps_the_previous_token(conn, real_setup, field, value, mark):
    boss = admin(conn)
    pending = _pending_with_token(conn, mark)
    _config_row(conn, "core/smtp_host", "smtp.example.com")
    if field != "smtp_from":
        _config_row(conn, "core/smtp_from", "noreply@example.com")
    _config_row(conn, "core/public_url", BASE)
    _config_row(conn, f"core/{field}", value)
    assert mail.account_ready(conn, ORIGIN) is False
    with pytest.raises(AccessError) as caught:
        account_flows.resend(conn, pending.id, actor=actor(boss), panel_origin=ORIGIN)
    assert caught.value.code == "MAIL_NOT_CONFIGURED"
    assert one(conn, "SELECT token_hash FROM account_token WHERE user_id = %s", (pending.id,))["token_hash"] == \
        token_hash(mark * 43)


# --- review round 6: the destination role is read current, not from the actor check's snapshot ---------

@pytest.mark.parametrize("late", ["scoped grant", "miniapp membership"])
def test_a_grant_or_membership_committed_after_the_actor_check_still_refuses_the_assignment(conn, monkeypatch, late):
    from agento.framework.tool_enablement import declared_tool_names as declared_tools

    delegate = _roles(conn)
    session, _ = sessions.create_session(conn, delegate)  # a real session: the actor check reads it first
    accounts.create_role(conn, "late", "Late")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO workspace (code, label) VALUES ('r6ws', 'r6ws')")
        ws = cur.lastrowid
    other = _test_connection(autocommit=True)
    real_holds = accounts._holds

    def holds_then_a_grant_commits(cur, role, leaf):
        answer = real_holds(cur, role, leaf)  # the actor check is done; its snapshot is open
        # the operator path (CLI): it takes no user lock, so it can commit while the assignment holds its own
        if late == "scoped grant":
            accounts.add_grant(other, "late", "tool", sorted(declared_tools())[0], workspace_id=ws)
        else:
            with other.cursor() as ocur:
                ocur.execute("INSERT INTO versioned_artifact (artifact_code, title) VALUES ('r6app', 'r6')")
                ocur.execute("INSERT INTO miniapp_member (artifact_code, role) VALUES ('r6app', 'late')")
        return answer

    monkeypatch.setattr(accounts, "_holds", holds_then_a_grant_commits)
    try:
        with pytest.raises(AccessError) as caught:
            accounts.create_user(conn, "late@example.com", "late", PASSWORD, actor=(delegate.id, "delegate", session.id))
        assert caught.value.code == "FORBIDDEN"
        assert accounts.get_user_by_username(conn, "late@example.com") is None
    finally:
        monkeypatch.undo()
        other.close()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM role_grant WHERE role = 'late'")
            cur.execute("DELETE FROM versioned_artifact WHERE artifact_code = 'r6app'")
            cur.execute("DELETE FROM workspace WHERE id = %s", (ws,))


# --- review round 7 -------------------------------------------------------------------------------------

def test_revoke_refuses_an_invitee_that_another_row_refers_to_and_keeps_both(conn):
    boss = admin(conn)
    pending, _ = invited(conn, "owner@example.com", boss=boss)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO schedule (source, title, owner_user_id, rrule, starts_at, timezone, enabled)"
                    " VALUES ('scheduler', 'mine', %s, 'FREQ=HOURLY', '2026-01-01 00:00:00', 'UTC', 1)", (pending.id,))
        sid = cur.lastrowid
    try:
        with pytest.raises(AccessError) as caught:
            account_flows.revoke(conn, pending.id, actor=actor(boss))
        assert caught.value.code == "ACCOUNT_IN_USE"
        assert accounts.get_user(conn, pending.id) is not None
        assert one(conn, "SELECT id FROM schedule WHERE id = %s", (sid,)) is not None
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM schedule WHERE id = %s", (sid,))
    account_flows.revoke(conn, pending.id, actor=actor(boss))  # nothing refers to it any more: allowed
    assert accounts.get_user(conn, pending.id) is None


def _launch(conn, user_id, mark):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO workspace (code, label) VALUES (%s, %s)", (f"lw{mark}", f"lw{mark}"))
        ws = cur.lastrowid
        cur.execute("INSERT INTO launch (id, token_hash, user_id, artifact_code, version_id, manifest_fingerprint,"
                    " allowed_actions, workspace_id, expires_at, exchange_redeemed_at)"
                    " VALUES (%s, %s, %s, 'lapp', 'v-1', %s, '[]', %s, NOW() + INTERVAL 1 HOUR, NOW())",
                    (f"l{mark}", token_hash(mark * 43), user_id, "f" * 64, ws))
    return mark * 43, ws


def _can_read(conn, token):
    from agento.framework.access import launches

    return launches.authorize_files(conn, [token], "lapp", "v-1")


@pytest.mark.parametrize("flow", ["confirm_reset", "change_password", "rename", "set_password", "same_name_rename",
                                  "admin_rename", "admin_password"])
def test_a_launch_issued_before_a_credential_change_loses_file_access(conn, flow):
    boss = admin(conn)
    user = accounts.create_user(conn, "alice@example.com", "user", PASSWORD)
    here, _ = sessions.create_session(conn, user)
    token, ws = _launch(conn, user.id, "Q")
    try:
        assert _can_read(conn, token) is True
        if flow == "confirm_reset":
            account_flows.request_reset(conn, "alice@example.com", panel_origin=ORIGIN)
            account_flows.confirm_reset(conn, last_token("alice@example.com"), OTHER)
        elif flow == "change_password":
            account_flows.change_password(conn, user.id, here.id, PASSWORD, OTHER)
        elif flow == "rename":
            account_flows.rename_user(conn, "alice@example.com", "alice2@example.com")
        elif flow == "same_name_rename":
            account_flows.rename_user(conn, "alice@example.com", "alice@example.com")
        elif flow == "admin_rename":
            account_flows.edit_user(conn, user.id, actor=actor(boss), username="alice2@example.com",
                                    current_password=PASSWORD)
        elif flow == "admin_password":
            account_flows.edit_user(conn, user.id, actor=actor(boss), password=OTHER, current_password=PASSWORD)
        else:
            accounts.set_password(conn, user.id, OTHER)
        assert _can_read(conn, token) is False
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM workspace WHERE id = %s", (ws,))


def test_can_reset_matches_what_send_reset_accepts(conn):
    """One predicate: the users list flag and the server never disagree."""
    boss = admin(conn)
    states = {
        "ok": accounts.create_user(conn, "ok@example.com", "user", PASSWORD),
        "legacy": accounts.create_user(conn, "legacyname", "user", PASSWORD),      # not a mailbox
        "nopass": accounts.create_user(conn, "np@example.com", "user", None),      # active, no password, not invited
        "off": accounts.create_user(conn, "off@example.com", "user", PASSWORD),
    }
    accounts.set_active(conn, states["off"].id, False)
    pending, _ = invited(conn, "pend@example.com", boss=boss)
    states["pending"] = pending
    flags = account_flows.reset_flags(conn, accounts.list_users(conn))
    for name, user in states.items():
        try:
            account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
            accepted = True
        except AccessError:
            accepted = False
        assert flags[user.id] is accepted, name
    assert flags[states["ok"].id] is True
    assert [flags[states[n].id] for n in ("legacy", "nopass", "off", "pending")] == [False] * 4


def test_the_revoke_route_answers_409_account_in_use(conn):
    from types import SimpleNamespace

    from agento.web import api
    boss = admin(conn)
    pending, _ = invited(conn, "owner2@example.com", boss=boss)
    session, _ = sessions.create_session(conn, boss)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO schedule (source, title, owner_user_id, rrule, starts_at, timezone, enabled)"
                    " VALUES ('scheduler', 'mine', %s, 'FREQ=HOURLY', '2026-01-01 00:00:00', 'UTC', 1)", (pending.id,))
        sid = cur.lastrowid
    try:
        req = SimpleNamespace(conn=conn, params={"id": str(pending.id)}, session=SimpleNamespace(user=boss, id=session.id))
        response = api.admin_revoke_invite(req)
        assert response.status == 409
        assert response.body["code"] == "ACCOUNT_IN_USE"
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM schedule WHERE id = %s", (sid,))


# --- account and mail events (D-MAIL-1) ---------------------------------------------------------

@pytest.fixture
def dispatched(monkeypatch):
    from agento.framework import event_manager

    seen: list[tuple[str, dict]] = []

    class Recorder:
        def dispatch(self, name, event):
            seen.append((name, dataclasses.asdict(event)))

    monkeypatch.setattr(event_manager, "get_event_manager", lambda: Recorder())
    return seen


def account_events(seen):
    return [e for e in seen if e[0].startswith("account_")]


def test_each_audited_account_action_dispatches_its_event_once_with_ids(conn, dispatched):
    def nth_token(n):
        assert wait_until(lambda: len([m for m in sent() if m["To"] == "new@example.com"]) == n)
        return token_of([m for m in sent() if m["To"] == "new@example.com"][-1])

    boss = admin(conn)
    user, token = invited(conn, boss=boss)
    account_flows.resend(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
    account_flows.accept_invite(conn, nth_token(2), PASSWORD)
    account_flows.send_reset(conn, user.id, actor=actor(boss), panel_origin=ORIGIN)
    account_flows.confirm_reset(conn, nth_token(3), OTHER)
    account_flows.request_reset(conn, "new@example.com", panel_origin=ORIGIN)
    nth_token(4)
    pending, _ = invited(conn, "pend@example.com", boss=boss)
    account_flows.revoke(conn, pending.id, actor=actor(boss))
    assert account_events(dispatched) == [
        ("account_invite_after", {"user_id": user.id, "actor_user_id": boss.id, "resent": False}),
        ("account_invite_after", {"user_id": user.id, "actor_user_id": boss.id, "resent": True}),
        ("account_invite_accept_after", {"user_id": user.id}),
        ("account_password_reset_request_after", {"user_id": user.id, "actor_user_id": boss.id}),
        ("account_password_reset_after", {"user_id": user.id}),
        ("account_password_reset_request_after", {"user_id": user.id, "actor_user_id": None}),
        ("account_invite_after", {"user_id": pending.id, "actor_user_id": boss.id, "resent": False}),
        ("account_invite_revoke_after", {"user_id": pending.id, "actor_user_id": boss.id}),
    ]
    assert wait_until(lambda: sum(n == "mail_send_after" for n, _ in dispatched) == 5)
    assert ("mail_send_after", {"kind": "account_invite", "user_id": user.id}) in dispatched
    assert ("mail_send_after", {"kind": "account_reset", "user_id": user.id}) in dispatched
    assert "new@example.com" not in repr(dispatched) and token not in repr(dispatched)


def test_a_reset_request_for_an_unknown_address_dispatches_nothing(conn, dispatched):
    assert account_flows.request_reset(conn, "nobody@example.com", panel_origin=ORIGIN) is False
    assert dispatched == []


def test_the_sent_mail_is_text_and_html_and_the_token_is_only_in_the_link(conn):
    _, token = invited(conn)
    msg = sent()[-1]
    assert msg.get_content_type() == "multipart/alternative"
    link = f"{BASE}/invite#{token}"
    page = msg.get_body(("html",)).get_content()
    assert page.replace(f'href="{link}"', "").replace(f">{link}<", "").count(token) == 0
    assert text_of(msg).count(token) == 1 and link in text_of(msg)
