"""Platform users, roles and role grants (PRD E2 §5, §5.1).

Every write owns its transaction: it takes all its ``user`` row locks in one statement in
ascending id order, re-checks the actor inside that transaction (still active, still the role
the route check authorized), writes, revokes what the change invalidates, and commits.
``create_launch`` locks its user row the same way, so a launch sees either the old access (and
is revoked with the rest) or the new one. ``actor`` is ``(user id, role)``; ``None`` is an
operator at the CLI or TUI: no actor check.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

import pymysql

from .. import i18n
from ..tool_enablement import declared_tool_names
from . import acl
from .passwords import MAX_PASSWORD, MIN_PASSWORD, dummy_verify, hash_password, verify_password

BUILTIN_ROLES = ("admin", "user")
ROLE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,15}$")
GRANT_KINDS = ("tool", "operation")
# A login is an e-mail address, or an older plain name. Lower case, at most 191 (the column).
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._@+-]{0,190}$")
_GRANT_LOCK = "agento.role_grant"
MAX_GRANT_NAMES = 1000
_ER_ROW_IS_REFERENCED, _ER_NO_REFERENCED_ROW = 1451, 1452

# A view grant reaches only a call scoped to that view; a workspace grant reaches the
# workspace and every view in it. A row with both or neither scope matches nothing.
_SCOPE_MATCH = (
    "((agent_view_id = %s AND workspace_id IS NULL)"
    " OR (agent_view_id IS NULL AND workspace_id = %s))"
)
# The rows a role page counts: one scope, or none for an admin panel operation.
_COUNTED = ("((workspace_id IS NULL) <> (agent_view_id IS NULL)"
            " OR (workspace_id IS NULL AND agent_view_id IS NULL AND grant_kind = 'operation'))")


@dataclass(frozen=True)
class User:
    id: int
    username: str
    role: str
    is_active: bool
    ui_locale: str | None = None
    # "none" | "open" | "expired": only a pending account made by an invitation has another value.
    invite_status: str = "none"


class AccessError(ValueError):
    """A refused access change; the message is safe to show an admin. ``code`` is what the panel translates."""

    def __init__(self, message: str, *, code: str | None = None, params: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.params = code, params


_USER_COLUMNS = "id, username, role, is_active, ui_locale"


def _user(row: dict) -> User:
    return User(id=row["id"], username=row["username"], role=row["role"], is_active=bool(row["is_active"]),
                ui_locale=row["ui_locale"], invite_status=row.get("invite_status", "none"))


def _lock_users(cur, where: str, params: tuple) -> dict[int, dict]:
    cur.execute(
        "SELECT id, role, is_active, password_hash IS NOT NULL AS has_password,"
        f" invited_at IS NOT NULL AS invited FROM `user` WHERE {where} ORDER BY id FOR UPDATE", params,
    )
    return {r["id"]: r for r in cur.fetchall()}


# (user id, role, session id): what the route check authorized. A caller with no session (a test, the CLI)
# may leave the session id out; a panel request never does.
Actor = tuple[int, str] | tuple[int, str, str]


def require_live_session(cur, user_id: int, session_id: str) -> None:
    """The request's session still belongs to the account, is unexpired and unrevoked. A locking
    read: this transaction may hold an older snapshot, and a revoke committed since must be seen
    (SEC-7). The one check for actor writes and for a launch."""
    cur.execute("SELECT 1 FROM session WHERE id = %s AND user_id = %s AND revoked_at IS NULL"
                " AND expires_at > NOW() FOR SHARE", (session_id, user_id))
    if not cur.fetchone():
        raise AccessError("not allowed", code="FORBIDDEN")


def _check_actor(cur, locked: dict[int, dict], actor: Actor | None, leaf: str) -> None:
    """The actor's locked row is still active and still has the role the route check saw, the
    session of the request is still live, and the role still holds ``leaf``, the panel leaf the
    route was authorized by. A request that passed the listener before a password reset revoked its
    session, or before a grant was removed, cannot write (SEC-7). Every actor write names its leaf."""
    if actor is None:
        return
    row = locked.get(actor[0])
    if not row or row["role"] != actor[1] or not row["is_active"]:
        raise AccessError("not allowed", code="FORBIDDEN")
    if len(actor) == 3:
        require_live_session(cur, actor[0], actor[2])
    if not _holds(cur, actor[1], leaf):
        raise AccessError("not allowed", code="FORBIDDEN")


def _admin_only(actor: Actor | None) -> None:
    """Only admin creates, edits or assigns an admin account (SEC-7)."""
    if actor is not None and actor[1] != "admin":
        raise AccessError("not allowed", code="FORBIDDEN")


# Tables that hold a role without conveying access by themselves: the account that has it, and its grants.
_ROLE_HOLDERS = {"user", "role_grant"}


def _role_conveys_only_leaves(cur, role: str, held: set[str]) -> bool:
    """True when the role conveys nothing but panel leaves inside ``held``. A role conveys access by
    (1) a ``role_grant`` row: a panel leaf, or a tool or operation grant on a workspace or agent_view,
    and (2) any other table with a foreign key to ``role.code``, e.g. a miniapp membership by role.
    The rule is strict on purpose: one scoped grant or one reference makes the role admin-only to
    assign, because "everything the role conveys" cannot be computed from here (SEC-7)."""
    cur.execute("SELECT code FROM role WHERE code = %s FOR UPDATE", (role,))  # grants and members wait for us
    # Locking reads from here: this transaction may hold an older snapshot (the actor check read the
    # session), and a plain SELECT would miss a grant or a membership committed since (SEC-7).
    cur.execute("SELECT grant_kind, name, workspace_id, agent_view_id FROM role_grant WHERE role = %s FOR SHARE",
                (role,))
    for g in cur.fetchall():
        if g["grant_kind"] != "operation" or g["workspace_id"] is not None or g["agent_view_id"] is not None \
                or g["name"] not in held:
            return False
    cur.execute("SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.KEY_COLUMN_USAGE"
                " WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME = 'role'"
                " AND REFERENCED_COLUMN_NAME = 'code'")
    for ref in cur.fetchall():
        if ref["t"] not in _ROLE_HOLDERS:
            cur.execute(f"SELECT 1 FROM `{ref['t']}` WHERE `{ref['c']}` = %s LIMIT 1 FOR SHARE", (role,))
            if cur.fetchone():
                return False
    return True


def _can_assign(cur, actor: Actor | None, role: str) -> bool:
    """May the actor give ``role``? Admin may give any role. Anyone else may give only a role that
    conveys nothing but panel leaves the actor holds itself, and never ``admin``. The one decision for
    invite, create, update and bulk role (SEC-7, CLS-1)."""
    if actor is None or actor[1] == "admin":
        return True
    if role == "admin":
        return False
    return _role_conveys_only_leaves(cur, role, _held(cur, actor[1], lock=True, registered=False))


def _require_assign(cur, actor: Actor | None, role: str) -> None:
    if not _can_assign(cur, actor, role):
        raise AccessError("not allowed", code="FORBIDDEN")


def _holds(cur, role: str, leaf: str) -> bool:
    """Does the role hold the panel leaf now? Admin holds every leaf of an enabled module."""
    return leaf in (acl.registry().resources if role == "admin" else _held(cur, role, lock=True))


def _lock_actor_and(cur, actor: Actor | None, *user_ids: int, leaf: str, admins: bool = False) -> dict[int, dict]:
    """Lock the actor and the targets in one statement, ascending id. ``admins=True`` adds every
    admin row to the same statement, so the last-admin count is read under the locks and two
    writers lock in one order (no deadlock)."""
    ids = sorted({i for i in (actor and actor[0], *user_ids) if i is not None})
    if not ids and not admins:
        return {}
    where = "id IN (" + ",".join(["%s"] * len(ids)) + ")" if ids else "0"
    if admins:
        where += " OR role = 'admin'"
    locked = _lock_users(cur, where, tuple(ids))
    _check_actor(cur, locked, actor, leaf)
    return locked


def _usable_admins(locked: dict[int, dict]) -> set[int]:
    """Admins that can sign in now: active, with a password. A pending admin does not count."""
    return {i for i, r in locked.items() if r["role"] == "admin" and r["is_active"] and r["has_password"]}


def _ensure_admin_remains(locked: dict[int, dict], leaving: set[int]) -> None:
    """Refuse a change that takes the last usable admin away. ``locked`` comes from
    ``_lock_actor_and(..., admins=True)``. Used by role change, deactivation, bulk role and the CLI."""
    usable = _usable_admins(locked)
    if usable & leaving and not usable - leaving:
        raise AccessError("the last administrator cannot be removed", code="LAST_ADMIN")


def _delete_tokens(cur, user_id: int) -> None:
    """Every outstanding reset or invite token of the account dies (password change, rename, deactivation)."""
    cur.execute("DELETE FROM account_token WHERE user_id = %s AND used_at IS NULL", (user_id,))


def _write_password(cur, user_id: int, password_hash: str) -> None:
    """The one place a password hash is written: it also ends every outstanding reset or invite token.
    The caller keeps its own session policy and its own commit."""
    cur.execute("UPDATE `user` SET password_hash = %s WHERE id = %s", (password_hash, user_id))
    _delete_tokens(cur, user_id)


def _in_transaction(conn, work):
    conn.begin()
    try:
        with conn.cursor() as cur:
            result = work(cur)
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise


def _revoke_sessions(cur, user_id: int) -> None:
    cur.execute("UPDATE session SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (user_id,))


def _revoke_launches(cur, user_id: int) -> None:
    cur.execute("UPDATE launch SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (user_id,))


def _check_username(username: str) -> None:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise AccessError(f"username must match {USERNAME_RE.pattern}", code="USERNAME_INVALID")


def _check_mailbox_name(username: object) -> None:
    """A new login name is one e-mail address (DECISIONS.md D-ACCOUNT-1): rename by an admin or the CLI."""
    from .. import mail  # here: mail imports bootstrap, which imports this module
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username) or not mail.valid_mailbox(username):
        raise AccessError("use one e-mail address", code="USERNAME_INVALID")


def _rename(cur, user_id: int, username: str) -> str | None:
    """Write the new name of a locked account: the old name, or None when it is already the name."""
    cur.execute("SELECT username FROM `user` WHERE id = %s FOR UPDATE", (user_id,))
    old = cur.fetchone()["username"]
    if old == username:
        return None
    try:
        cur.execute("UPDATE `user` SET username = %s WHERE id = %s", (username, user_id))
    except pymysql.err.IntegrityError:
        raise AccessError("username already exists", code="USERNAME_TAKEN") from None
    return old


def _verify_own_password(cur, user_id: int, given: object) -> None:
    """The account's own password, checked on its locked row: the change of the own password and the
    confirmation of an admin edit (DECISIONS.md D-ACCOUNT-6)."""
    cur.execute("SELECT password_hash FROM `user` WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not verify_password(given if isinstance(given, str) else "", row["password_hash"] if row else None):
        raise AccessError("the current password is wrong", code="PASSWORD_WRONG")


def _check_role(cur, role: str) -> None:
    """Inside the writer's transaction; the FK is the backstop for a role deleted after this."""
    if isinstance(role, str) and ROLE_CODE_RE.fullmatch(role):
        cur.execute("SELECT 1 FROM role WHERE code = %s", (role,))
        if cur.fetchone():
            return
    raise AccessError("unknown role", code="ROLE_UNKNOWN")


def _hash(password: str) -> str:
    try:
        return hash_password(password)
    except ValueError as exc:
        raise AccessError(str(exc),
                          code="PASSWORD_INVALID", params={"min": MIN_PASSWORD, "max": MAX_PASSWORD}) from None


def create_user(conn, username: str, role: str, password: str | None, *, actor: Actor | None = None) -> User:
    """A new account. From the panel the name is one e-mail address (Q6); the CLI still takes a plain name,
    whose jobs never link (CODE-5). The account's earlier jobs link to it by email (identity.py)."""
    from . import identity

    if actor is None:
        _check_username(username)
    else:
        _check_mailbox_name(username)
    password_hash = _hash(password) if password is not None else None
    ui_locale = i18n.account_language(conn)

    def work(cur):
        _lock_actor_and(cur, actor, leaf="admin.users.create")
        if password_hash is not None:
            # Who chooses the password holds the address's linked reads (D-IDENTITY-3): only admin; a delegated
            # creator invites, so the mailbox owner accepts (owner, 2026-12-14).
            _admin_only(actor)
        _check_role(cur, role)
        _require_assign(cur, actor, role)
        try:
            cur.execute(
                "INSERT INTO `user` (username, password_hash, role, ui_locale) VALUES (%s, %s, %s, %s)",
                (username, password_hash, role, ui_locale),
            )
        except pymysql.err.IntegrityError as exc:
            if exc.args[0] == _ER_NO_REFERENCED_ROW:
                raise AccessError("unknown role", code="ROLE_UNKNOWN") from None
            raise AccessError("username already exists", code="USERNAME_TAKEN") from None
        writer.queue(cur, cur.lastrowid, emails=(username,))
        return User(id=writer.user_id, username=username, role=role, is_active=True, ui_locale=ui_locale)

    with identity.writing(conn, "create") as writer:
        return _in_transaction(conn, work)


def get_user(conn, user_id: int) -> User | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM `user` WHERE id = %s", (user_id,))
        row = cur.fetchone()
    return _user(row) if row else None


def get_user_by_username(conn, username: str) -> User | None:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        return None
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM `user` WHERE username = %s", (username,))
        row = cur.fetchone()
    return _user(row) if row else None


def authenticate(conn, username: str, password: str) -> User | None:
    with conn.cursor() as cur:
        return authenticate_in(cur, username, password)


def authenticate_in(cur, username: str, password: str, *, lock: bool = False) -> User | None:
    """``lock=True`` holds the user row until the caller's transaction ends (sign-in)."""
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        dummy_verify(password)
        return None
    cur.execute(
        f"SELECT {_USER_COLUMNS}, password_hash FROM `user` WHERE username = %s"
        + (" FOR UPDATE" if lock else ""), (username,),
    )
    row = cur.fetchone()
    ok = verify_password(password, row["password_hash"] if row else None)
    if not ok or not row["is_active"]:
        return None
    return _user(row)


# An account is invited while it has the provenance and no password. "open" needs a live invite
# token and an active account (deactivation deletes the tokens); else "expired".
_INVITE_STATUS = (
    "CASE WHEN invited_at IS NULL OR password_hash IS NOT NULL THEN 'none'"
    " WHEN is_active = 1 AND EXISTS (SELECT 1 FROM account_token t WHERE t.user_id = u.id"
    " AND t.kind = 'invite' AND t.used_at IS NULL AND t.expires_at > NOW()) THEN 'open'"
    " ELSE 'expired' END"
)


# An account that can act: active, and not a pending invitee (an invitation with no password yet).
# The one predicate for a module that gives something to a user (a schedule owner, a member).
USABLE_ACCOUNT_SQL = "is_active = 1 AND (invited_at IS NULL OR password_hash IS NOT NULL)"


def list_users(conn) -> list[User]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_USER_COLUMNS}, {_INVITE_STATUS} AS invite_status FROM `user` u ORDER BY username")
        return [_user(r) for r in cur.fetchall()]


def _require_target(locked: dict[int, dict], user_id: int) -> dict:
    if user_id not in locked:
        raise AccessError("user not found", code="USER_NOT_FOUND")
    return locked[user_id]


def update_user(conn, user_id: int, *, role: str | None = None, active: bool | None = None,
                password: str | None = None, username: str | None = None, current_password: str | None = None,
                actor: Actor | None = None,
                after_commit: Callable[[tuple[bool, bool, User]], None] | None = None) -> tuple[bool, bool, User]:
    """Apply every given field in one transaction: all of them or none. A new name or password needs an
    admin actor who types their own password (``current_password``, DECISIONS.md D-ACCOUNT-6): whoever holds
    an account's password or mailbox holds its per-user rights, which no role check bounds.
    Returns ``(renamed, password_set, the user as written)``: read in the same transaction, so a revoke
    that runs after the commit cannot turn a done edit into an error. ``after_commit(result)`` runs right after
    the commit (the audit line), before a rename relinks the jobs of both names (identity.py)."""
    from . import identity

    if active is not None and not isinstance(active, bool):
        raise AccessError("is_active must be a boolean", code="INVALID_REQUEST")
    takeover = username is not None or password is not None
    # The new values are checked (and the password hashed, which is slow) outside the locks, but a refusal
    # waits until the actor is authorized and confirmed: no answer about the new values before that.
    refusal, password_hash = None, None
    try:
        if username is not None:
            _check_mailbox_name(username)
        password_hash = _hash(password) if password is not None else None
    except AccessError as exc:
        refusal = exc

    def work(cur):
        locked = _lock_actor_and(cur, actor, user_id, admins=True, leaf="admin.users.edit")
        if _require_target(locked, user_id)["role"] == "admin" or takeover:
            _admin_only(actor)
        if actor is not None and (takeover or current_password is not None):
            _verify_own_password(cur, actor[0], current_password)
        if takeover and actor is not None and actor[0] == user_id:
            raise AccessError("change your own account on the profile page", code="SELF_EDIT")
        if refusal is not None:
            raise refusal
        old = _rename(cur, user_id, username) if username is not None else None
        renamed = old is not None
        if renamed and writer is not None:
            writer.queue(cur, user_id, emails=(old, username))
        if (role is not None and role != "admin") or active is False:
            _ensure_admin_remains(locked, {user_id})
        if role is not None:
            _check_role(cur, role)
            _require_assign(cur, actor, role)
            try:
                cur.execute("UPDATE `user` SET role = %s WHERE id = %s", (role, user_id))
            except pymysql.err.IntegrityError:
                raise AccessError("unknown role", code="ROLE_UNKNOWN") from None
        if active is not None:
            cur.execute("UPDATE `user` SET is_active = %s WHERE id = %s", (1 if active else 0, user_id))
        if password_hash is not None:
            _write_password(cur, user_id, password_hash)
        if role is not None or active is False or password_hash is not None or renamed:
            _revoke_sessions(cur, user_id)
            _revoke_launches(cur, user_id)  # a miniapp launch is a bearer too (SEC-7)
        if active is False or renamed:  # a link mailed to the old name must not work (SEC-7)
            _delete_tokens(cur, user_id)
        cur.execute(f"SELECT {_USER_COLUMNS}, {_INVITE_STATUS} AS invite_status FROM `user` u WHERE id = %s",
                    (user_id,))  # the list's status: a renamed pending invite is "expired" here too
        return renamed, password_hash is not None, _user(cur.fetchone())

    def run():
        result = _in_transaction(conn, work)
        if after_commit is not None:
            after_commit(result)
        return result

    if username is None:
        writer = None
        return run()
    with identity.writing(conn, "rename") as writer:
        return run()


def set_ui_locale(conn, user_id: int, tag: str) -> None:
    """The account's own display language. It changes no access, so no session is revoked."""
    with conn.cursor() as cur:
        cur.execute("UPDATE `user` SET ui_locale = %s WHERE id = %s", (tag, user_id))
    conn.commit()


def set_role(conn, user_id: int, role: str, *, actor: Actor | None = None) -> None:
    update_user(conn, user_id, role=role, actor=actor)


def set_active(conn, user_id: int, active: bool, *, actor: Actor | None = None) -> None:
    update_user(conn, user_id, active=active, actor=actor)


def set_password(conn, user_id: int, password: str) -> None:
    """The operator (CLI) sets a password: no actor, so no confirmation."""
    update_user(conn, user_id, password=password)


def grantable_operations() -> dict[str, str]:
    """``{id: title}`` of the operations an admin may grant: every ``acl.json`` ``operations``
    entry of the framework and the enabled modules. Admin has the module ones built in
    (``can_see_*`` check the role first)."""
    return dict(acl.registry().operations)


def is_builtin_resource(role: str, operation: str) -> bool:
    """Admin has every module operation built in (the module checks the role before the
    grant); a framework operation is a grant for every role."""
    return role == "admin" and operation not in acl.registry().core_operations


def _check_scope(workspace_id, agent_view_id) -> None:
    if (workspace_id is None) == (agent_view_id is None):
        raise AccessError("set exactly one of workspace or agent_view", code="INVALID_REQUEST")


def _check_grant(conn, kind: str, name: str, workspace_id, agent_view_id) -> None:
    if kind not in GRANT_KINDS:
        raise AccessError(f"grant kind must be one of {', '.join(GRANT_KINDS)}", code="INVALID_REQUEST")
    if name in acl.registry().resources:
        if kind != "operation" or workspace_id is not None or agent_view_id is not None:
            raise AccessError(f"{name} is an admin panel operation: it takes no workspace or agent_view",
                              code="GRANT_SCOPE_INVALID", params={"name": name})
        return
    _check_scope(workspace_id, agent_view_id)
    if kind == "operation" and name not in (operations := grantable_operations()):
        raise AccessError(f"operation must be one of {', '.join(sorted(operations))}", code="OPERATION_UNKNOWN")
    if kind == "tool" and name not in declared_tool_names(conn):
        raise AccessError(f"no module declares tool {name!r}", code="TOOL_UNKNOWN", params={"tool": name})


def add_grant(conn, role: str, kind: str, name: str, *, workspace_id: int | None = None,
              agent_view_id: int | None = None) -> int:
    """An operator write (CLI): the panel writes through ``set_role_grants``."""
    _check_grant(conn, kind, name, workspace_id, agent_view_id)

    def work(cur):
        _grant_lock(cur)
        _check_role(cur, role)
        cur.execute(
            "SELECT id FROM role_grant WHERE role = %s AND grant_kind = %s AND name = %s"
            " AND workspace_id <=> %s AND agent_view_id <=> %s",
            (role, kind, name, workspace_id, agent_view_id),
        )
        row = cur.fetchone()
        if row:
            return row["id"]
        try:
            cur.execute(
                "INSERT INTO role_grant (role, grant_kind, name, workspace_id, agent_view_id)"
                " VALUES (%s, %s, %s, %s, %s)",
                (role, kind, name, workspace_id, agent_view_id),
            )
        except pymysql.err.IntegrityError:
            raise AccessError("unknown role, workspace or agent_view", code="GRANT_TARGET_UNKNOWN") from None
        return cur.lastrowid

    try:
        return _in_transaction(conn, work)
    finally:
        _release_grant_lock(conn)


def _grant_lock(cur) -> None:
    # role_grant has no unique key (both scope columns are nullable), so a named lock
    # stops two writers from both seeing no duplicate and both inserting.
    cur.execute("SELECT GET_LOCK(%s, 5) AS got", (_GRANT_LOCK,))
    if cur.fetchone()["got"] != 1:
        raise AccessError("busy, retry", code="BUSY")


def _release_grant_lock(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("DO RELEASE_LOCK(%s)", (_GRANT_LOCK,))


def _revoke_role_launches(cur, role: str, workspace_id, agent_view_id) -> None:
    # A launch is re-authorized per request against its row, not against role_grant.
    scope, value = ("l.agent_view_id = %s", agent_view_id) if agent_view_id is not None \
        else ("l.workspace_id = %s", workspace_id)
    cur.execute(
        "UPDATE launch l JOIN `user` u ON u.id = l.user_id SET l.revoked_at = NOW()"
        f" WHERE u.role = %s AND l.revoked_at IS NULL AND {scope}",
        (role, value),
    )


def remove_grant(conn, grant_id: int) -> None:
    """An operator write (CLI), as ``add_grant``."""
    def work(cur):
        cur.execute("SELECT role, workspace_id, agent_view_id FROM role_grant WHERE id = %s", (grant_id,))
        grant = cur.fetchone()
        if not grant:
            raise AccessError("grant not found", code="GRANT_NOT_FOUND")
        _lock_users(cur, "role = %s", (grant["role"],))
        cur.execute("DELETE FROM role_grant WHERE id = %s", (grant_id,))
        if cur.rowcount != 1:
            raise AccessError("grant not found", code="GRANT_NOT_FOUND")
        _revoke_role_launches(cur, grant["role"], grant["workspace_id"], grant["agent_view_id"])

    _in_transaction(conn, work)


def _names(value, what: str) -> set[str]:
    if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
        raise AccessError(f"{what} must be a list of names", code="INVALID_REQUEST")
    return set(value)


def set_role_grants(conn, role: str, *, workspace_id: int | None = None, agent_view_id: int | None = None,
                    tools: list[str], operations: list[str], actor: Actor | None = None) -> dict:
    """Make the role's grants at exactly this scope the given names, in one transaction.

    No scope is the admin panel: its operations are the ACL leaves (``acl.registry()``), and an actor that is not
    admin adds or removes only the ones its own role holds. A name already granted at the view's
    workspace is never inserted at the view (it is redundant); a view row that is already there
    stays. Removing anything ends the role's launches in the scope, as ``remove_grant`` does.
    Returns ``{added, removed}`` (counts).
    """
    is_global = workspace_id is None and agent_view_id is None
    if not is_global:
        _check_scope(workspace_id, agent_view_id)
    want_tools, want_ops = _names(tools, "tools"), _names(operations, "operations")
    if len(want_tools) + len(want_ops) > MAX_GRANT_NAMES:
        raise AccessError(f"at most {MAX_GRANT_NAMES} names per scope",
                          code="GRANT_TOO_MANY", params={"max": MAX_GRANT_NAMES})
    operations_known = set(acl.registry().resources) if is_global else set(grantable_operations())
    if unknown := want_ops - operations_known:
        raise AccessError(f"operation must be one of {', '.join(sorted(operations_known))}", code="OPERATION_UNKNOWN")
    if is_global and want_tools:
        raise AccessError("the admin panel scope takes no tools", code="INVALID_REQUEST")
    if not is_global and (unknown := sorted(want_tools - declared_tool_names(conn))):
        raise AccessError(f"no module declares tool {unknown[0]!r}", code="TOOL_UNKNOWN", params={"tool": unknown[0]})
    # ponytail: the tree lists the tools of enabled modules only, so a row for a tool of a
    # disabled module is outside this write and kept (it works again when the module does).
    replaceable = {("operation", n) for n in operations_known}
    if not is_global:
        replaceable |= {("tool", n) for n in declared_tool_names(conn, enabled_only=True)}
    want = {("tool", n) for n in want_tools} | {("operation", n) for n in want_ops}

    def work(cur):
        locked = _lock_users(cur, "role = %s OR id = %s", (role, actor and actor[0]))
        _check_actor(cur, locked, actor, "admin.roles.edit")
        _grant_lock(cur)
        _check_role(cur, role)
        _lock_role(cur, role)  # an assignment of the role reads its grants under the same lock
        inherited: set = set()
        if agent_view_id is not None:
            cur.execute("SELECT workspace_id FROM agent_view WHERE id = %s", (agent_view_id,))
            view = cur.fetchone()
            if not view:
                raise AccessError("agent_view not found", code="AGENT_VIEW_NOT_FOUND")
            cur.execute(
                "SELECT grant_kind, name FROM role_grant WHERE role = %s AND workspace_id = %s"
                " AND agent_view_id IS NULL FOR UPDATE", (role, view["workspace_id"]),
            )
            inherited = {(r["grant_kind"], r["name"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT id, grant_kind, name FROM role_grant WHERE role = %s"
            " AND workspace_id <=> %s AND agent_view_id <=> %s FOR UPDATE",
            (role, workspace_id, agent_view_id),
        )
        current = cur.fetchall()
        have = {(r["grant_kind"], r["name"]) for r in current}
        # A redundant view row (the workspace grants it too) stays: dropping it changes no access
        # but would end the role's launches here.
        dropped = [r for r in current if (key := (r["grant_kind"], r["name"])) in replaceable
                   and key not in want and key not in inherited]
        drop = [r["id"] for r in dropped]
        add = sorted(want - have - inherited)
        # Under the grant lock, so the actor's own leaves cannot change while this checks them.
        if is_global and actor is not None and actor[1] != "admin" and \
                ({n for _k, n in add} | {r["name"] for r in dropped}) - _held(cur, actor[1], lock=True):
            raise AccessError("not allowed", code="FORBIDDEN")
        if drop:
            cur.execute("DELETE FROM role_grant WHERE id IN (" + ",".join(["%s"] * len(drop)) + ")", drop)
            _revoke_role_launches(cur, role, workspace_id, agent_view_id)
        if add:
            try:
                cur.execute(
                    "INSERT INTO role_grant (role, grant_kind, name, workspace_id, agent_view_id) VALUES "
                    + ",".join(["(%s, %s, %s, %s, %s)"] * len(add)),
                    [v for kind, name in add for v in (role, kind, name, workspace_id, agent_view_id)],
                )
            except pymysql.err.IntegrityError:
                raise AccessError("unknown role, workspace or agent_view", code="GRANT_TARGET_UNKNOWN") from None
        return {"added": len(add), "removed": len(drop)}

    try:
        return _in_transaction(conn, work)
    finally:
        _release_grant_lock(conn)


def list_roles(conn) -> list[dict]:
    """``[{code, label, builtin, users, scopes}]``: ``scopes`` counts the scopes with a grant."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT r.code, r.label, COALESCE(u.n, 0) AS users, COALESCE(g.n, 0) AS scopes FROM role r"
            " LEFT JOIN (SELECT role, COUNT(*) AS n FROM `user` GROUP BY role) u ON u.role = r.code"
            # A valid row has one scope or none (the admin panel), so the three counts never overlap.
            " LEFT JOIN (SELECT role, COUNT(DISTINCT workspace_id) + COUNT(DISTINCT agent_view_id)"
            "  + MAX(workspace_id IS NULL AND agent_view_id IS NULL) AS n"
            f"  FROM role_grant WHERE {_COUNTED} GROUP BY role) g"
            " ON g.role = r.code ORDER BY r.label"
        )
        return [{"code": r["code"], "label": r["label"], "builtin": r["code"] in BUILTIN_ROLES,
                 "users": int(r["users"]), "scopes": int(r["scopes"])} for r in cur.fetchall()]


def role_scopes(conn, role: str) -> list[dict]:
    """``[{workspace_id, agent_view_id, tools, operations}]``: grant counts per scope; both ids
    ``None`` is the admin panel."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT workspace_id, agent_view_id, SUM(grant_kind = 'tool') AS tools,"
            " SUM(grant_kind = 'operation') AS operations FROM role_grant"
            f" WHERE role = %s AND {_COUNTED}"
            " GROUP BY workspace_id, agent_view_id ORDER BY workspace_id, agent_view_id",
            (role,),
        )
        return [{"workspace_id": r["workspace_id"], "agent_view_id": r["agent_view_id"],
                 "tools": int(r["tools"]), "operations": int(r["operations"])} for r in cur.fetchall()]


def _check_label(label) -> str:
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 64:
        raise AccessError("label must have 1 to 64 characters", code="ROLE_LABEL_INVALID")
    return label.strip()


def _duplicate_role(exc: pymysql.err.IntegrityError) -> AccessError:
    return AccessError("a role with this label already exists" if "uk_role_label" in str(exc)
                       else "a role with this code already exists",
                       code="ROLE_LABEL_TAKEN" if "uk_role_label" in str(exc) else "ROLE_CODE_TAKEN")


def create_role(conn, code: str, label: str, *, actor: Actor | None = None) -> dict:
    if not isinstance(code, str) or not ROLE_CODE_RE.fullmatch(code):
        raise AccessError("code must match ^[a-z][a-z0-9_]{1,15}$", code="ROLE_CODE_INVALID")
    label = _check_label(label)

    def work(cur):
        _lock_actor_and(cur, actor, leaf="admin.roles.create")
        try:
            cur.execute("INSERT INTO role (code, label) VALUES (%s, %s)", (code, label))
        except pymysql.err.IntegrityError as exc:
            raise _duplicate_role(exc) from None
        return {"code": code, "label": label, "builtin": code in BUILTIN_ROLES, "users": 0, "scopes": 0}

    return _in_transaction(conn, work)


def _lock_role(cur, code: str) -> None:
    # The grammar first: the column collation is case-insensitive, so 'Admin' would match admin.
    if not isinstance(code, str) or not ROLE_CODE_RE.fullmatch(code):
        raise AccessError("role not found", code="ROLE_NOT_FOUND")
    cur.execute("SELECT code FROM role WHERE code = %s FOR UPDATE", (code,))
    if not cur.fetchone():
        raise AccessError("role not found", code="ROLE_NOT_FOUND")


def rename_role(conn, code: str, label: str, *, actor: Actor | None = None) -> None:
    """The label only: the code is the key ``user.role`` and ``role_grant.role`` hold."""
    label = _check_label(label)

    def work(cur):
        _lock_actor_and(cur, actor, leaf="admin.roles.edit")
        _lock_role(cur, code)
        try:
            cur.execute("UPDATE role SET label = %s WHERE code = %s", (label, code))
        except pymysql.err.IntegrityError as exc:
            raise _duplicate_role(exc) from None

    _in_transaction(conn, work)


def _in_use(n: int) -> AccessError:
    return AccessError("1 user has this role" if n == 1 else f"{n} users have this role",
                       code="ROLE_IN_USE", params={"count": n})


def delete_role(conn, code: str, *, actor: Actor | None = None) -> None:
    """A built-in role or a role with users is refused. Its grants go with it (FK cascade);
    no launch needs a revoke, because no user holds the role."""
    if code in BUILTIN_ROLES:
        raise AccessError("a built-in role cannot be deleted", code="ROLE_BUILTIN")

    def work(cur):
        _lock_actor_and(cur, actor, leaf="admin.roles.delete")
        _lock_role(cur, code)
        cur.execute("SELECT COUNT(*) AS n FROM `user` WHERE role = %s", (code,))
        if n := cur.fetchone()["n"]:
            raise _in_use(n)
        try:
            cur.execute("DELETE FROM role WHERE code = %s", (code,))
        except pymysql.err.IntegrityError as exc:
            # A user got the role after the count: the FK (no action) refuses the delete.
            if exc.args[0] == _ER_ROW_IS_REFERENCED:
                raise _in_use(1) from None
            raise

    _in_transaction(conn, work)


def list_grants(conn, role: str | None = None) -> list[dict]:
    sql = "SELECT id, role, grant_kind, name, workspace_id, agent_view_id, created_at FROM role_grant"
    params: tuple = ()
    if role is not None:
        sql, params = sql + " WHERE role = %s", (role,)
    with conn.cursor() as cur:
        cur.execute(sql + " ORDER BY role, grant_kind, name, id", params)
        return list(cur.fetchall())


def _granted(conn, role: str, kind: str, workspace_id, agent_view_id) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT DISTINCT name FROM role_grant WHERE role = %s AND grant_kind = %s AND {_SCOPE_MATCH}"
            " ORDER BY name",
            (role, kind, agent_view_id, workspace_id),
        )
        return [r["name"] for r in cur.fetchall()]


def permitted_tools(conn, role: str, workspace_id: int | None, agent_view_id: int | None) -> list[str]:
    return _granted(conn, role, "tool", workspace_id, agent_view_id)


def has_operation(conn, role: str, operation: str, workspace_id: int | None, agent_view_id: int | None) -> bool:
    return operation in _granted(conn, role, "operation", workspace_id, agent_view_id)


def visible_agent_views(conn, user: User) -> list[dict]:
    sql = "SELECT v.id, v.code, v.label, v.workspace_id FROM agent_view v"
    params: tuple = ()
    if user.role != "admin":
        sql += (
            " WHERE EXISTS (SELECT 1 FROM role_grant g WHERE g.role = %s AND ("
            "(g.agent_view_id = v.id AND g.workspace_id IS NULL)"
            " OR (g.agent_view_id IS NULL AND g.workspace_id = v.workspace_id)))"
        )
        params = (user.role,)
    with conn.cursor() as cur:
        cur.execute(sql + " ORDER BY v.code", params)
        return list(cur.fetchall())


def operation_views(conn, role: str, operation: str) -> list[dict]:
    """The views where the role holds the operation (view or workspace grant), in one query."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT v.id, v.code, v.label, v.workspace_id FROM agent_view v WHERE EXISTS ("
            "SELECT 1 FROM role_grant g WHERE g.role = %s AND g.grant_kind = 'operation' AND g.name = %s AND ("
            "(g.agent_view_id = v.id AND g.workspace_id IS NULL)"
            " OR (g.agent_view_id IS NULL AND g.workspace_id = v.workspace_id))) ORDER BY v.code",
            (role, operation),
        )
        return list(cur.fetchall())


def can_reach(conn, user: User, *, workspace_id: int | None, agent_view_id: int | None) -> bool:
    if user.role == "admin":
        return True
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT 1 FROM role_grant WHERE role = %s AND {_SCOPE_MATCH} LIMIT 1",
            (user.role, agent_view_id, workspace_id),
        )
        return cur.fetchone() is not None


def scope_is_active(conn, agent_view_id: int | None) -> bool:
    """Is the scope still live — the view and the workspace holding it?

    A second predicate beside `can_reach()`, never folded into it: E2's admin screens call
    `can_reach()`/`visible_agent_views()` precisely in order to administer a deactivated
    view, so an active check inside them would make such a view unreactivatable. A caller
    that must not act on a dead scope calls the pair.

    `agent_view_id is None` is True: there is no scope left to deactivate. That is the
    deleted-view case (`ON DELETE SET NULL`), not the deactivated-view case.
    """
    if agent_view_id is None:
        return True
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM agent_view v JOIN workspace w ON w.id = v.workspace_id "
            "WHERE v.id = %s AND v.is_active = 1 AND w.is_active = 1",
            (agent_view_id,),
        )
        return cur.fetchone() is not None


def _held(cur, role: str, *, lock: bool = False, registered: bool = True) -> set[str]:
    """The panel leaves the role holds. ``lock``: a current read, for a decision made in a transaction
    that may hold an older snapshot. ``registered=False`` keeps the names of leaves of disabled modules."""
    cur.execute(
        "SELECT name FROM role_grant WHERE role = %s AND grant_kind = 'operation'"
        " AND workspace_id IS NULL AND agent_view_id IS NULL" + (" FOR SHARE" if lock else ""), (role,),
    )
    names = {r["name"] for r in cur.fetchall()}
    return names & acl.registry().resources if registered else names


def held_admin(conn, role: str) -> list[str]:
    """The admin panel leaves the role holds: all of them for admin. A leaf of a disabled
    module is not in the registry, so nobody holds it until the module is enabled again."""
    if role == "admin":
        return sorted(acl.registry().resources)
    with conn.cursor() as cur:
        return sorted(_held(cur, role))


def may(conn, user: User, acl: str | tuple[str, ...]) -> bool:
    """Does the user hold the leaf, or (a tuple) any one of the leaves?"""
    leaves = {acl} if isinstance(acl, str) else set(acl)
    return user.is_active and not leaves.isdisjoint(held_admin(conn, user.role))
