"""Account flows: change own password, reset by e-mail, invite, bulk role, admin edit, rename.

Each flow is ONE transaction that holds the user row lock (SEC-7): the token check, the
eligibility check, the write and the session revoke all happen under it. A token is 256 bits;
only its SHA-256 is stored; it is single use (one atomic UPDATE wins). A mail slot is reserved
before the transaction and released on rollback, so nothing is stored that cannot be mailed
(CODE-8). The mail is sent by ``framework.mail`` after the commit.

The audit trail is one structured log line per event (``event``, ``user_id``, ``actor_user_id``).
It never holds an e-mail address, a token, a password or an address of a client (SEC-4, SEC-6).
"""
from __future__ import annotations

import json
import logging
import queue
import secrets
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass

import pymysql

from .. import i18n, mail
from ..auth_context import resolve_auth_ttls
from ..events import (
    AccountInviteAcceptedEvent,
    AccountInvitedEvent,
    AccountInviteRevokedEvent,
    AccountPasswordResetEvent,
    AccountPasswordResetRequestedEvent,
)
from ..toolbox_capability import token_hash
from . import account_mail, accounts, identity
from .accounts import (
    USERNAME_RE,
    AccessError,
    Actor,
    User,
    _admin_only,
    _can_assign,
    _check_actor,
    _check_mailbox_name,
    _check_role,
    _delete_tokens,
    _ensure_admin_remains,
    _hash,
    _in_transaction,
    _lock_actor_and,
    _lock_users,
    _rename,
    _require_assign,
    _require_target,
    _revoke_launches,
    _revoke_sessions,
    _verify_own_password,
    _write_password,
)
from .sessions import Session, _insert_session

RESET_TTL_SECONDS = 3600
INVITE_TTL_SECONDS = 7 * 24 * 3600
PURGE_AFTER_DAYS = 30
PURGE_BATCH = 100
MAX_BULK = 200
RESET_QUEUE_SIZE = 100
_ER_NO_REFERENCED_ROW = 1452

AUDIT = logging.getLogger("agento.account_audit")
if not AUDIT.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    AUDIT.addHandler(_handler)
    AUDIT.setLevel(logging.INFO)
    AUDIT.propagate = False
logger = logging.getLogger(__name__)


def _actor_id(actor: Actor | None) -> int | None:
    return actor[0] if actor else None


def _audit(event: str, user_id: int | None, actor: Actor | None, **more) -> None:
    AUDIT.info(json.dumps({"event": event, "user_id": user_id, "actor_user_id": _actor_id(actor), **more}))


@dataclass(frozen=True)
class _Mail:
    to: str
    kind: str       # "reset" | "invite"
    locale: str | None
    token: str
    user_id: int


def _send_account_mail(relay: mail.Relay, base: str, outgoing: _Mail) -> None:
    """Runs in the mail pool, after the commit."""
    composed = account_mail.compose(outgoing.kind, outgoing.locale, base, outgoing.token, outgoing.to)
    mail.send(relay, outgoing.to, composed.subject, composed.text, require_tls=True, html=composed.html,
              related=composed.logo, kind=f"account_{outgoing.kind}", user_id=outgoing.user_id)


def _dispatch(name: str, event: object) -> None:
    from ..event_manager import get_event_manager

    get_event_manager().dispatch(name, event)


def _issue(cur, user_id: int, kind: str) -> str:
    """A new token; every older open token of the account dies."""
    _delete_tokens(cur, user_id)
    token = secrets.token_urlsafe(32)
    ttl = RESET_TTL_SECONDS if kind == "reset" else INVITE_TTL_SECONDS
    cur.execute(
        "INSERT INTO account_token (user_id, kind, token_hash, expires_at)"
        " VALUES (%s, %s, %s, NOW() + INTERVAL %s SECOND)", (user_id, kind, token_hash(token), ttl),
    )
    return token


def purge_expired(conn) -> None:
    """Delete old expired rows, one bounded batch, in its own statement after a commit (CODE-8).
    A failure only logs: a purge must never fail the flow that called it."""
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM account_token WHERE expires_at < NOW() - INTERVAL %s DAY LIMIT %s",
                        (PURGE_AFTER_DAYS, PURGE_BATCH))
        conn.commit()
    except Exception as exc:
        logger.warning("account token purge failed: %s", type(exc).__name__)


def _setup(conn, panel_origin: str) -> tuple[mail.Relay, str]:
    try:
        found = mail.account_setup(conn, panel_origin)
    except Exception as exc:  # a config that cannot be read fails closed
        logger.warning("mail setup unreadable: %s", type(exc).__name__)
        found = None
    if found is None:
        raise AccessError("the server cannot send e-mail", code="MAIL_NOT_CONFIGURED")
    return found


def _mailing(conn, panel_origin: str, work: Callable):
    """Run ``work(cur)`` -> ``(value, _Mail | None)`` in one transaction with a mail slot held
    from before it to after the commit."""
    relay, base = _setup(conn, panel_origin)
    slot = mail.reserve()
    if slot is None:
        raise AccessError("the mail queue is full", code="MAIL_BUSY")
    try:
        value, outgoing = _in_transaction(conn, work)
    except BaseException:
        slot.release()
        raise
    if outgoing is None:
        slot.release()
    else:
        slot.submit(lambda: _send_account_mail(relay, base, outgoing))
    purge_expired(conn)
    return value


def _pending(row: dict) -> bool:
    return bool(row["invited"]) and not row["has_password"]


def _account(cur, user_id: int) -> dict:
    """Name and language, read under the user row lock. A stored name that is not one plain mailbox
    (a legacy account) is refused before any token is issued or deleted (SEC-9)."""
    # FOR UPDATE: a current read; a plain SELECT would answer from the snapshot of an earlier read
    cur.execute("SELECT username, ui_locale FROM `user` WHERE id = %s FOR UPDATE", (user_id,))
    account = cur.fetchone()
    if not mail.valid_mailbox(account["username"]):
        raise AccessError("this account name is not an e-mail address", code="USERNAME_INVALID")
    return account


def _account_name(cur, user_id: int) -> str | None:
    cur.execute("SELECT username FROM `user` WHERE id = %s FOR UPDATE", (user_id,))
    row = cur.fetchone()
    return row["username"] if row else None


def invite(conn, username: str, role: str, locale: str | None, *, actor: Actor, panel_origin: str) -> User:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username) or not mail.valid_mailbox(username):
        raise AccessError("use one e-mail address", code="USERNAME_INVALID")
    if locale is not None and locale not in i18n.current().languages:
        raise AccessError("language not available", code="LOCALE_UNSUPPORTED", params={"ui_locale": locale})
    tag = locale or i18n.account_language(conn)

    def work(cur):
        _lock_actor_and(cur, actor, leaf=INVITE_LEAF)
        _check_role(cur, role)
        _require_assign(cur, actor, role)
        try:
            cur.execute("INSERT INTO `user` (username, password_hash, role, ui_locale, invited_at)"
                        " VALUES (%s, NULL, %s, %s, NOW())", (username, role, tag))
        except pymysql.err.IntegrityError as exc:
            if exc.args[0] == _ER_NO_REFERENCED_ROW:
                raise AccessError("unknown role", code="ROLE_UNKNOWN") from None
            raise AccessError("username already exists", code="USERNAME_TAKEN") from None
        user = User(id=cur.lastrowid, username=username, role=role, is_active=True, ui_locale=tag,
                    invite_status="open")
        writer.queue(cur, user.id, emails=(username,))
        return user, _Mail(username, "invite", tag, _issue(cur, user.id, "invite"), user.id)

    with identity.writing(conn, "invite") as writer:
        user = _mailing(conn, panel_origin, work)
        _audit("invite_sent", user.id, actor)
        _dispatch("account_invite_after", AccountInvitedEvent(user_id=user.id, actor_user_id=_actor_id(actor), resent=False))
    return user


INVITE_LEAF, EDIT_LEAF = "admin.users.invite", "admin.users.edit"


def _target(cur, actor: Actor, user_id: int, leaf: str) -> dict:
    row = _require_target(_lock_actor_and(cur, actor, user_id, leaf=leaf), user_id)
    if row["role"] == "admin":
        _admin_only(actor)
    return row


def resend(conn, user_id: int, *, actor: Actor, panel_origin: str) -> None:
    def work(cur):
        row = _target(cur, actor, user_id, INVITE_LEAF)
        if not _pending(row):
            raise AccessError("this account was not invited", code="NOT_INVITED")
        if not row["is_active"]:
            raise AccessError("this account is inactive", code="USER_INACTIVE")
        account = _account(cur, user_id)
        return None, _Mail(account["username"], "invite", account["ui_locale"], _issue(cur, user_id, "invite"), user_id)

    _mailing(conn, panel_origin, work)
    _audit("invite_sent", user_id, actor)
    _dispatch("account_invite_after", AccountInvitedEvent(user_id=user_id, actor_user_id=_actor_id(actor), resent=True))


# Tables whose rows go with the account by its own right: its tokens, sessions, launches and channel mappings.
_OWN_ROWS = {"account_token", "session", "launch", "user_identity"}


def _referenced(cur, user_id: int) -> bool:
    """Does a row outside ``_OWN_ROWS`` hold a foreign key to this account? Found from the schema, so a
    module's table is covered without being named here. Locking reads: the transaction may hold a snapshot."""
    cur.execute("SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.KEY_COLUMN_USAGE"
                " WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME = 'user'"
                " AND REFERENCED_COLUMN_NAME = 'id'")
    for ref in cur.fetchall():
        if ref["t"] not in _OWN_ROWS:
            cur.execute(f"SELECT 1 FROM `{ref['t']}` WHERE `{ref['c']}` = %s LIMIT 1 FOR SHARE", (user_id,))
            if cur.fetchone():
                return True
    return False


def revoke(conn, user_id: int, *, actor: Actor) -> None:
    """Delete a pending invited account; its tokens and sessions go with it (FK cascade). An account that
    any other row refers to is refused: the cascade would delete that row without its owner's own
    authorization and audit (SEC-7)."""
    def work(cur):
        if not _pending(_target(cur, actor, user_id, INVITE_LEAF)):
            raise AccessError("this account was not invited", code="NOT_INVITED")
        if _referenced(cur, user_id):
            raise AccessError("this account is used by other data", code="ACCOUNT_IN_USE")
        cur.execute("SELECT requester_key FROM user_identity WHERE user_id = %s FOR UPDATE", (user_id,))
        keys = tuple(r["requester_key"] for r in cur.fetchall())
        writer.queue(cur, user_id, keys=keys, emails=(_account_name(cur, user_id),), linked_to=user_id)
        cur.execute("DELETE FROM `user` WHERE id = %s", (user_id,))

    with identity.writing(conn, "revoke") as writer:
        _in_transaction(conn, work)
        _audit("invite_revoked", user_id, actor)
        _dispatch("account_invite_revoke_after", AccountInviteRevokedEvent(user_id=user_id, actor_user_id=_actor_id(actor)))


def reset_refusal(row: dict, username: str) -> AccessError | None:
    """Why an admin cannot send this account a reset link, or None. The one predicate: ``send_reset`` raises
    it and the users list shows ``can_reset`` from it, so the button and the server never disagree."""
    if not row["has_password"]:
        return AccessError("this account has no password yet", code="INVALID_REQUEST")
    if not row["is_active"]:
        return AccessError("this account is inactive", code="USER_INACTIVE")
    if not mail.valid_mailbox(username):
        return AccessError("this account name is not an e-mail address", code="USERNAME_INVALID")
    return None


def reset_flags(conn, users: list) -> dict[int, bool]:
    """``{user id: can_reset}`` for the users list, from ``reset_refusal``."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, is_active, password_hash IS NOT NULL AS has_password, username FROM `user`")
        return {r["id"]: reset_refusal(r, r["username"]) is None for r in cur.fetchall()}


def send_reset(conn, user_id: int, *, actor: Actor, panel_origin: str) -> None:
    """An admin sends a reset link. The admin never sees a password or a token."""
    def work(cur):
        row = _target(cur, actor, user_id, EDIT_LEAF)
        if refusal := reset_refusal(row, _account_name(cur, user_id) or ""):  # the name, read under the lock
            raise refusal
        account = _account(cur, user_id)
        return None, _Mail(account["username"], "reset", account["ui_locale"], _issue(cur, user_id, "reset"), user_id)

    _mailing(conn, panel_origin, work)
    _audit("password_reset_requested", user_id, actor)
    _dispatch("account_password_reset_request_after",
              AccountPasswordResetRequestedEvent(user_id=user_id, actor_user_id=_actor_id(actor)))


def request_reset(conn, username: str, *, panel_origin: str) -> bool:
    """The worker side of a self-service reset request. An unknown, inactive or passwordless
    account and a known one take this one path and return to the caller with no difference it
    can see; the route answers 202 before this runs."""
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username) or not mail.valid_mailbox(username):
        return False
    try:
        found = mail.account_setup(conn, panel_origin)
    except Exception as exc:  # a config that cannot be read fails closed
        logger.warning("mail setup unreadable: %s", type(exc).__name__)
        found = None
    slot = mail.reserve() if found else None
    if found is None or slot is None:
        logger.warning("password reset request dropped: no mail setup or no free slot")
        return False
    relay, base = found

    def work(cur):
        cur.execute("SELECT id FROM `user` WHERE username = %s", (username,))
        row = cur.fetchone()
        if not row:
            return None, None
        locked = _lock_users(cur, "id = %s", (row["id"],)).get(row["id"])
        if not locked or not locked["is_active"] or not locked["has_password"]:
            return None, None
        try:
            account = _account(cur, row["id"])
        except AccessError:
            return None, None
        if account["username"] != username:  # renamed between the lookup and the lock (SEC-7)
            return None, None
        return row["id"], _Mail(account["username"], "reset", account["ui_locale"], _issue(cur, row["id"], "reset"), row["id"])

    try:
        user_id, outgoing = _in_transaction(conn, work)
    except BaseException:
        slot.release()
        raise
    if outgoing is None:
        slot.release()
        return False

    slot.submit(lambda: _send_account_mail(relay, base, outgoing))
    purge_expired(conn)
    _audit("password_reset_requested", user_id, None)
    _dispatch("account_password_reset_request_after",
              AccountPasswordResetRequestedEvent(user_id=user_id, actor_user_id=None))
    return True


_RESETS: queue.Queue = queue.Queue(maxsize=RESET_QUEUE_SIZE)
_WORKER: threading.Thread | None = None
_WORKER_LOCK = threading.Lock()


def _reset_worker() -> None:
    while True:
        connect, username, panel_origin = _RESETS.get()
        conn = None
        try:
            conn = connect()
            request_reset(conn, username, panel_origin=panel_origin)
        except Exception as exc:
            logger.warning("password reset request failed: %s", type(exc).__name__)
        finally:
            if conn is not None:
                conn.close()


def enqueue_reset(connect: Callable, username: str, panel_origin: str) -> bool:
    """Put the address in the bounded queue. False when the queue is full (the route still
    answers the same and logs the drop)."""
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_reset_worker, name="reset-requests", daemon=True)
            _WORKER.start()
    try:
        _RESETS.put_nowait((connect, username, panel_origin))
    except queue.Full:
        logger.warning("password reset request dropped: the queue is full")
        return False
    return True


def _invalid_token() -> AccessError:
    return AccessError("this link is not valid", code="TOKEN_INVALID")


def _redeem(cur, token: str, kind: str) -> dict:
    """Consume the token under the user row lock and return the locked, eligible user row.
    Any failure raises TOKEN_INVALID, so the transaction ends with the token unspent."""
    if not isinstance(token, str) or not token:
        raise _invalid_token()
    cur.execute("SELECT id, user_id FROM account_token WHERE token_hash = %s AND kind = %s"
                " AND used_at IS NULL AND expires_at > NOW()", (token_hash(token), kind))
    found = cur.fetchone()
    if not found:
        raise _invalid_token()
    row = _lock_users(cur, "id = %s", (found["user_id"],)).get(found["user_id"])
    # The UPDATE is the single use: of two concurrent redeems, one row count is 1.
    cur.execute("UPDATE account_token SET used_at = NOW() WHERE id = %s AND used_at IS NULL"
                " AND expires_at > NOW()", (found["id"],))
    if cur.rowcount != 1 or not row or not row["is_active"]:
        raise _invalid_token()
    row["id"] = found["user_id"]
    return row


def _known_token(conn, token: str, kind: str) -> None:
    """Refuse an unknown, spent or expired token BEFORE the password is hashed (scrypt is the cost
    an anonymous caller must not be able to buy with a made-up token). ``_redeem`` still decides."""
    found = None
    if isinstance(token, str) and token:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM account_token WHERE token_hash = %s AND kind = %s AND used_at IS NULL"
                        " AND expires_at > NOW()", (token_hash(token), kind))
            found = cur.fetchone()
        conn.commit()
    if not found:
        raise _invalid_token()


def confirm_reset(conn, token: str, password: str) -> None:
    _known_token(conn, token, "reset")
    password_hash = _hash(password)

    def work(cur):
        row = _redeem(cur, token, "reset")
        if not row["has_password"]:
            raise _invalid_token()
        _write_password(cur, row["id"], password_hash)
        _revoke_sessions(cur, row["id"])
        _revoke_launches(cur, row["id"])
        return row["id"]

    user_id = _in_transaction(conn, work)
    _audit("password_reset_done", user_id, None)
    _dispatch("account_password_reset_after", AccountPasswordResetEvent(user_id=user_id))


def accept_invite(conn, token: str, password: str) -> tuple[Session, str]:
    """Set the first password of an invited account and sign it in."""
    _known_token(conn, token, "invite")
    password_hash = _hash(password)
    ttl = resolve_auth_ttls(conn, None)["session_max_ttl"]

    def work(cur):
        row = _redeem(cur, token, "invite")
        if not _pending(row):
            raise _invalid_token()
        _write_password(cur, row["id"], password_hash)
        cur.execute("SELECT id, username, role, is_active, ui_locale FROM `user` WHERE id = %s FOR UPDATE",
                    (row["id"],))
        user = accounts._user(cur.fetchone())
        return user, _insert_session(cur, user, ttl)

    user, signed_in = _in_transaction(conn, work)
    _audit("invite_accepted", user.id, None)
    _dispatch("account_invite_accept_after", AccountInviteAcceptedEvent(user_id=user.id))
    return signed_in


def change_password(conn, user_id: int, session_id: str, current: str, new: str) -> None:
    """Under the user row lock: the account is active, the requesting session is its own, live
    and unrevoked (logout and reset take the same lock), the current password is right. Then
    write and end every OTHER session."""
    new_hash = _hash(new)

    def work(cur):
        row = _lock_users(cur, "id = %s", (user_id,)).get(user_id)
        cur.execute("SELECT 1 FROM session WHERE id = %s AND user_id = %s AND revoked_at IS NULL"
                    " AND expires_at > NOW()", (session_id, user_id))
        if not row or not row["is_active"] or not cur.fetchone():
            raise AccessError("not allowed", code="FORBIDDEN")
        _verify_own_password(cur, user_id, current)
        _write_password(cur, user_id, new_hash)
        cur.execute("UPDATE session SET revoked_at = NOW() WHERE user_id = %s AND id <> %s"
                    " AND revoked_at IS NULL", (user_id, session_id))
        # A launch is not bound to a session; one issued before the change may be the thief's. The user
        # opens the app again from the panel in one click, so every launch ends (SEC-7).
        _revoke_launches(cur, user_id)

    _in_transaction(conn, work)
    _audit("password_changed", user_id, (user_id, ""))


def bulk_set_role(conn, ids: list[int], role: str, *, actor: Actor) -> list[dict]:
    """Set one role on many accounts in one transaction. Each id gets ``{id, status}``; a skipped
    one has a ``code``. The admin rows are locked with the targets, in ascending id order."""
    ids = list(dict.fromkeys(ids))
    if not 0 < len(ids) <= MAX_BULK:
        raise AccessError(f"give 1 to {MAX_BULK} users", code="INVALID_REQUEST")

    def skip(i: int, code: str) -> dict:
        return {"id": i, "status": "skipped", "code": code}

    def work(cur):
        locked = _lock_actor_and(cur, actor, *ids, admins=True, leaf=EDIT_LEAF)
        try:
            _check_role(cur, role)
        except AccessError:
            return [skip(i, "ROLE_UNKNOWN") for i in ids]
        assignable = _can_assign(cur, actor, role)
        results, changed = [], []
        for i in ids:
            row = locked.get(i)
            if i == actor[0]:
                results.append(skip(i, "SELF_CHANGE"))
            elif row is None:
                results.append(skip(i, "USER_NOT_FOUND"))
            elif (row["role"] == "admin" and actor[1] != "admin") or not assignable:
                results.append(skip(i, "FORBIDDEN"))
            elif row["role"] == role:
                results.append(skip(i, "ROLE_UNCHANGED"))
            else:
                try:
                    if role != "admin":
                        _ensure_admin_remains(locked, {i})
                except AccessError:
                    results.append(skip(i, "LAST_ADMIN"))
                    continue
                row["role"] = role  # the next decision sees it
                changed.append(i)
                results.append({"id": i, "status": "changed"})
        if changed:  # three statements for all of them, not three per user (CODE-8)
            marks = ",".join(["%s"] * len(changed))
            try:
                cur.execute(f"UPDATE `user` SET role = %s WHERE id IN ({marks})", (role, *changed))
            except pymysql.err.IntegrityError:  # the role was deleted since the check: nothing changed
                gone = set(changed)
                return [skip(r["id"], "ROLE_UNKNOWN") if r["id"] in gone else r for r in results]
            cur.execute(f"UPDATE session SET revoked_at = NOW() WHERE user_id IN ({marks}) AND revoked_at IS NULL",
                        changed)
            cur.execute(f"UPDATE launch SET revoked_at = NOW() WHERE user_id IN ({marks}) AND revoked_at IS NULL",
                        changed)
        return results

    results = _in_transaction(conn, work)
    changed = [r["id"] for r in results if r["status"] == "changed"]
    if changed:
        _audit("roles_bulk_assigned", None, actor, user_ids=changed)
    return results


def edit_user(conn, user_id: int, *, actor: Actor, **fields) -> tuple[bool, accounts.User]:
    """An admin edit from the panel (``accounts.update_user``), with one audit line for each name or
    password it changed (DECISIONS.md D-ACCOUNT-6). Returns (the user's sessions ended, the user)."""
    def audit(result) -> None:
        renamed, password_set, _ = result
        if renamed:
            _audit("user_renamed", user_id, actor)
        if password_set:
            _audit("password_set_by_admin", user_id, actor)

    renamed, password_set, user = accounts.update_user(conn, user_id, actor=actor, after_commit=audit, **fields)
    return renamed or password_set or fields.get("role") is not None or fields.get("active") is False, user


def rename_user(conn, old: str, new: str) -> None:
    """An operator write (CLI). The new name is one mailbox. Sessions and tokens of the account end,
    also when the name does not change."""
    _check_mailbox_name(new)

    def work(cur):
        cur.execute("SELECT id FROM `user` WHERE username = %s", (old,))
        found = cur.fetchone()
        if not found:
            raise AccessError("user not found", code="USER_NOT_FOUND")
        _check_actor(cur, _lock_users(cur, "id = %s", (found["id"],)), None, "")
        if _account_name(cur, found["id"]) != old:  # renamed or removed since the lookup (SEC-7)
            raise AccessError("user not found", code="USER_NOT_FOUND")
        if _rename(cur, found["id"], new) is not None:
            writer.queue(cur, found["id"], emails=(old, new))
        _revoke_sessions(cur, found["id"])
        _revoke_launches(cur, found["id"])
        _delete_tokens(cur, found["id"])
        return found["id"]

    with identity.writing(conn, "rename") as writer:
        _audit("user_renamed", _in_transaction(conn, work), None)
