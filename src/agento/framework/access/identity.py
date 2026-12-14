"""Requester -> panel user link (DECISIONS.md D-IDENTITY-1 to D-IDENTITY-4).

Every job carries the requester its channel gave (``job.requester_*``). ``decide`` is the one rule that
turns it into ``job.requester_user_id``: the publish runs it at the INSERT (``resolve_for_insert``), and
``relink`` runs it again after an identity change (a mapping, a rename, a new or removed account).

Identity writers (map, unmap, rename, create, invite, revoke) hold the named lock ``agento.identity``
and work in two transactions: T1 makes the change and queues an ``identity_relink`` row, T2 relinks
at READ COMMITTED and deletes that row. A T2 that fails leaves the row for the cron job
(``user:link-requesters --pending``). A stored link is a hint only: every read checks it again with
``LINK_CURRENT``, so a stale link grants nothing.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime

import pymysql

from ..job_models import JobRequester, RequesterTrust

logger = logging.getLogger(__name__)

RELINK_BATCH = 500
RELINK_READS = 50  # reads of one batch: values with no job left cost a read each (CODE-8)
RELINK_SCAN = 10_000  # job ids a sweep batch examines, so a --days repair never scans all history at once
PENDING_BATCHES = 20
LOCK = "agento.identity"
FLAG_PATH = "agent_view/identity/link_requesters"
PANEL_PREFIX = "user:"
_LINK_TRUSTS = (RequesterTrust.ACCOUNT.value, RequesterTrust.DOMAIN.value)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SURROGATE = re.compile("[\ud800-\udfff]")
# A key whose last part is empty or Python's None names nobody: an old Bitbucket job with no reviewer
# uuid stored `bitbucket:account:None`, shared by every such job. It is never mapped or offered.
_NAMELESS = re.compile(r".*:(None)?")
# ``valid_key``'s strip and ``_CONTROL`` as an ICU pattern: the picker drops these keys in SQL, before LIMIT.
_UNMAPPABLE = r"^[[:space:]]|[[:space:]]$|[\x{0}-\x{1f}\x{7f}]"
_ISOLATION_LEVELS = {"READ-UNCOMMITTED", "READ-COMMITTED", "REPEATABLE-READ", "SERIALIZABLE"}
_ER_DUP_ENTRY = 1062
_MAX_ID = 4_294_967_295  # INT UNSIGNED
_ASCII_ID = re.compile(r"[0-9]{1,10}")

def link_by_mapping(me: str) -> str:
    """Step 2 of the rule on today's mapping, as SQL for the job row `j` and the user id SQL ``me``."""
    return f"""EXISTS (SELECT 1 FROM user_identity i
             WHERE i.requester_key = j.requester_key COLLATE utf8mb4_0900_bin AND i.user_id = {me})"""


def link_by_email(username: str) -> str:
    """Step 3: the job's verified e-mail is the username SQL ``username`` and no mapping holds the key. The
    caller makes sure the username is one mailbox (``link_params``, ``_mailbox``)."""
    return f"""(j.requester_trust IN ('account', 'domain')
        AND j.requester_email = {username} AND j.requester_email = {username} COLLATE utf8mb4_0900_bin
        AND NOT EXISTS (SELECT 1 FROM user_identity i
                         WHERE i.requester_key = j.requester_key COLLATE utf8mb4_0900_bin))"""


def link_current(me: str, username: str) -> str:
    """Steps 2-3 of the rule on today's mapping, as SQL for the job row `j`, with ``me`` / ``username`` the SQL
    of the user (step 1, the flag, and the view's reach are checked by the caller; step 0 never grants read)."""
    return (f"j.requester_user_id = {me} AND j.requester_key NOT LIKE 'user:%%' COLLATE utf8mb4_0900_bin AND ("
            f"{link_by_mapping(me)} OR {link_by_email(username)})")


# For the reader: pass ``link_params(user)``.
LINK_CURRENT = link_current("%(me)s", "%(username)s")


def link_params(user) -> dict:
    """``me`` / ``username`` for ``LINK_CURRENT``. A login name that is not one mailbox is sent as "", which no
    stored e-mail equals (``normalize_email`` stores none), so a plain name cannot take the e-mail branch
    (SEC-9). Not NULL: ``NULL COLLATE utf8mb4_0900_bin`` is an error."""
    return {"me": user.id, "username": user.username if _mailbox(user.username) else ""}


def show_requester(conn, row: dict, flags: dict) -> str | None:
    """A run's requester label: the panel username for a panel job, or for a channel job while its link is
    current by the whole rule (the job view's flag on, a mapping, or an e-mail that is one mailbox); else the
    channel's display name; a job of another view than the conversation's (a sub-agent) shows its display name.
    ``row`` has ``requester_key``, ``username``, ``job_view``, ``conversation_view``, ``by_mapping``, ``by_email``
    and ``display_name``; ``flags`` caches ``link_enabled`` per view (SEC-7)."""
    name, key = row["username"], row["requester_key"] or ""
    # Only a job of the conversation's own view names a user: the reader reached that view, never a
    # sub-agent's other view (SEC-7).
    if name is None or row["job_view"] is None or row["job_view"] != row["conversation_view"]:
        return row["display_name"]
    if key.startswith(PANEL_PREFIX):
        return name
    if row["by_mapping"] or (row["by_email"] and _mailbox(name)):
        view = row["job_view"]
        if view not in flags:
            flags[view] = link_enabled(conn, view)
        if flags[view]:
            return name
    return row["display_name"]


def _mailbox(value: object) -> bool:
    from .. import mail  # here: mail imports bootstrap, which imports accounts

    return mail.valid_mailbox(value)


def key_sha(key: str) -> str:
    """What an audit line holds for a requester key: never the key itself (SEC-6)."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def source_of(key: str) -> str:
    return key.split(":", 1)[0]


def parse_id(text: str) -> int | None:
    """A user id written as ASCII digits within INT UNSIGNED, else None (``str.isdigit`` takes "²")."""
    if not _ASCII_ID.fullmatch(text):
        return None
    value = int(text)
    return value if value <= _MAX_ID else None


def _panel_user_id(key: str | None) -> int | None:
    if not key or not key.startswith(PANEL_PREFIX):
        return None
    return parse_id(key[len(PANEL_PREFIX):])


def valid_key(key: object) -> str:
    """A requester key an admin may map: 1-255 characters after strip, no control character, no lone surrogate
    (UTF-8 cannot carry it), not ``user:``."""
    from .accounts import AccessError

    if isinstance(key, str):
        key = key.strip()
        if (1 <= len(key) <= 255 and not _CONTROL.search(key) and not key.startswith(PANEL_PREFIX)
                and not _NAMELESS.fullmatch(key) and not _SURROGATE.search(key)):
            return key
    raise AccessError("invalid requester key", code="REQUESTER_KEY_INVALID")


def _mappable(key: str) -> bool:
    from .accounts import AccessError

    try:
        return valid_key(key) == key
    except AccessError:
        return False


def decide(key: str | None, email: str | None, trust: RequesterTrust | str, *, link_on: bool,
           panel_user_id: int | None, mapped_user_id: int | None, email_user_id: int | None) -> int | None:
    """The one rule (plan § The rule): panel key, then flag, then mapping, then a trusted email."""
    if key is not None and key.startswith(PANEL_PREFIX):
        return panel_user_id
    if not link_on:
        return None
    if mapped_user_id is not None:
        return mapped_user_id
    if getattr(trust, "value", trust) in _LINK_TRUSTS and _mailbox(email) and email_user_id is not None:
        return email_user_id
    return None


def link_enabled(conn, agent_view_id: int | None) -> bool:
    """The view's ``identity/link_requesters`` (agent_view -> workspace -> default). Unset, unparsable or a
    view that is gone -> False (SEC-9)."""
    from ..config_resolver import ScopedConfigService
    from ..scoped_config import Scope

    try:
        if agent_view_id is None:
            svc = ScopedConfigService(conn, strict=True)
        else:
            svc = ScopedConfigService(conn, Scope.AGENT_VIEW, agent_view_id, strict=True)
    except LookupError:
        return False
    value = svc.get(FLAG_PATH)
    return value is not None and value.strip().lower() in ("1", "true", "yes")


def _email_user_ids(cur, emails: Sequence[str], *, lock: bool) -> dict[str, int]:
    """``{email: user id}`` for the accounts whose name is exactly the email (byte-exact)."""
    if not emails:
        return {}
    marks = ",".join(["%s"] * len(emails))
    cur.execute(f"SELECT id, username FROM `user` WHERE username IN ({marks})"
                f"{' FOR SHARE' if lock else ''}", tuple(emails))
    return {r["username"]: r["id"] for r in cur.fetchall() if r["username"] in emails}


def _mapped_user_ids(cur, keys: Sequence[str], *, lock: bool) -> dict[str, int]:
    if not keys:
        return {}
    marks = ",".join(["%s"] * len(keys))
    cur.execute(f"SELECT requester_key, user_id FROM user_identity WHERE requester_key IN ({marks})"
                f"{' FOR SHARE' if lock else ''}", tuple(keys))
    return {r["requester_key"]: r["user_id"] for r in cur.fetchall()}


def _existing_user_ids(cur, ids: Sequence[int]) -> set[int]:
    if not ids:
        return set()
    cur.execute(f"SELECT id FROM `user` WHERE id IN ({','.join(['%s'] * len(ids))})", tuple(ids))
    return {r["id"] for r in cur.fetchall()}


def resolve_for_insert(cur, requester: JobRequester | None, agent_view_id: int | None) -> int | None:
    """The link of a job just inserted (plan § Concurrency protocol, publish bullet). The lookups are
    locking reads, so they see the newest committed mapping at any isolation level."""
    if requester is None:
        return None
    panel_id = _panel_user_id(requester.key)
    if requester.key.startswith(PANEL_PREFIX):
        exists = panel_id is not None and panel_id in _existing_user_ids(cur, (panel_id,))
        return decide(requester.key, requester.email, requester.trust, link_on=False,
                      panel_user_id=panel_id if exists else None, mapped_user_id=None, email_user_id=None)
    if not link_enabled(cur.connection, agent_view_id):
        return None
    email_ids = (_email_user_ids(cur, (requester.email,), lock=True)
                 if requester.trust.value in _LINK_TRUSTS and requester.email else {})
    mapped = _mapped_user_ids(cur, (requester.key,), lock=True)
    return decide(requester.key, requester.email, requester.trust, link_on=True, panel_user_id=None,
                  mapped_user_id=mapped.get(requester.key), email_user_id=email_ids.get(requester.email or ""))


@contextmanager
def identity_lock(conn) -> Iterator[None]:
    """The named lock every identity writer holds (``_grant_lock`` pattern). No publish takes it."""
    from .accounts import AccessError

    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 5) AS got", (LOCK,))
        if cur.fetchone()["got"] != 1:
            raise AccessError("busy, retry", code="BUSY")
    try:
        yield
    finally:
        try:
            with conn.cursor() as cur:
                cur.execute("DO RELEASE_LOCK(%s)", (LOCK,))
        except pymysql.err.Error:
            # A lost connection already freed its named lock; the caller's committed T1 stands, and the
            # queued relink row is the cron's (PLN-3). A live connection that fails here is a real error.
            if conn.open:
                raise
            logger.warning("identity lock: connection lost before release")


@contextmanager
def read_committed(conn) -> Iterator[None]:
    """Run the next transactions of this session at READ COMMITTED; restore the saved level after."""
    with conn.cursor() as cur:
        cur.execute("SELECT @@SESSION.transaction_isolation AS iso")
        saved = cur.fetchone()["iso"]
        cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
    if saved not in _ISOLATION_LEVELS:
        raise RuntimeError("unknown isolation level")
    try:
        yield
    finally:
        with conn.cursor() as cur:
            cur.execute(f"SET SESSION TRANSACTION ISOLATION LEVEL {saved.replace('-', ' ')}")


_JOB_COLUMNS = ("id, source, agent_view_id, requester_key, requester_email, requester_trust, "
                "requester_user_id, created_at")


Cursor = tuple[int, int]  # (value number, last job id read): where the next batch starts


Value = tuple[str, str, list, Callable[[dict], bool]]


def _values(keys, emails, linked_to) -> list[Value]:
    """The relink's values in order: each key, each e-mail, then the linked user; no value is a sweep. Each is
    ``(index, index equality, params, keep)``. ``job.requester_key`` and ``requester_email`` are byte-exact
    (``utf8mb4_0900_bin``, 065), so the index range of a value is that value and nothing like it (SEC-7). SQL has
    only that equality, so ``LIMIT`` bounds the rows a read examines; ``keep`` is the overlap rule, in Python: a
    later kind of value skips the rows an earlier kind holds (key and e-mail never change), so a job that two
    values match is read, and counted, once (CODE-8)."""
    keyset, emailset = set(keys), set(emails)
    values: list[Value] = [("idx_job_requester_key", "requester_key = %s", [k], lambda r: True) for k in keys]
    values += [("idx_job_requester_email", "requester_email = %s", [e], lambda r: r["requester_key"] not in keyset)
               for e in emails]
    if linked_to is not None:
        values.append(("idx_job_requester_user", "requester_user_id = %s", [linked_to],
                       lambda r: r["requester_key"] not in keyset and r["requester_email"] not in emailset))
    return values or [("PRIMARY", "requester_key IS NOT NULL", [], lambda r: True)]


def _candidates(cur, value: Value, *, after: int, upto: int | None) -> list[dict]:
    """The next rows of one value in id order, at most ``RELINK_BATCH``, ``FOR SHARE``: forced on the value's index
    (a sweep: on the primary key, ids ``after < id <= upto``), with no other condition. The plan is forced
    because a planner's scan of a whole index would lock, and wait on, other values' rows. So the read examines and
    locks only rows of its value (or its id window), takes the locks in ascending id order, and waits for a
    matching job a publish has not committed yet (SCL-1)."""
    index, where, params = value[0], value[1], list(value[2])
    if upto is not None:
        where += " AND id <= %s"
        params.append(upto)
    cur.execute(f"SELECT {_JOB_COLUMNS} FROM job FORCE INDEX ({index}) WHERE {where} AND id > %s ORDER BY id"
                " LIMIT %s FOR SHARE",
                (*params, after, RELINK_BATCH))
    return list(cur.fetchall())


def _assert_relink_context(cur) -> None:
    cur.execute("SELECT IS_USED_LOCK(%s) = CONNECTION_ID() AS held, @@transaction_isolation AS iso", (LOCK,))
    row = cur.fetchone()
    if not row["held"]:
        raise RuntimeError(f"relink needs the {LOCK} lock")
    if row["iso"] != "READ-COMMITTED":
        raise RuntimeError("relink runs at READ COMMITTED")


def _relink(cur, *, keys: Sequence[str] = (), emails: Sequence[str] = (), linked_to: int | None = None,
            since: datetime | None = None, until: int | None = None, dry_run: bool = False,
            start: Cursor = (0, 0)) -> tuple[Counter, Cursor | None]:
    """One batch: ``Counter{(source, old link, new link): jobs}`` and where the next batch starts (None when
    done). A batch is one locking read of one value (``_candidates``). A value with no job left locks nothing
    at READ COMMITTED, so the batch goes on to the next value, for at most ``RELINK_READS`` reads; after a read
    that found jobs it stops. ``since`` (a sweep only) keeps the jobs created since then."""
    if not keys and not emails and linked_to is None and since is None:
        raise ValueError("relink needs a filter")
    if since is not None and until is None:
        raise ValueError("a sweep needs its last job id (sweep_top)")
    _assert_relink_context(cur)
    values = _values(keys, emails, linked_to)
    n, after = start
    for _ in range(RELINK_READS):
        if n >= len(values):
            break
        sweep = not values[n][2]
        # A sweep examines one id window a batch (CODE-8), up to the last job when it started.
        upto = min(after + RELINK_SCAN, until) if sweep and until is not None else None
        rows = _candidates(cur, values[n], after=after, upto=upto)
        keep = values[n][3]
        wanted = [r for r in rows if keep(r) and (since is None or r["created_at"] >= since)]
        changes = _apply(cur, wanted, dry_run) if wanted else Counter()
        if len(rows) == RELINK_BATCH:
            return changes, (n, rows[-1]["id"])
        if sweep:
            # The next job past the window and up to `until`, by a locking read: it waits for a publish not
            # committed yet; the next window starts at that job, past any id gap.
            cur.execute("SELECT id FROM job FORCE INDEX (PRIMARY) WHERE id > %s AND id <= %s ORDER BY id LIMIT 1"
                        " FOR SHARE", (upto, until))
            nxt = cur.fetchone()
            return changes, ((n, nxt["id"] - 1) if nxt else None)
        if rows:
            return changes, ((n + 1, 0) if n + 1 < len(values) else None)
        n, after = n + 1, 0
    return Counter(), ((n, 0) if n < len(values) else None)


def _apply(cur, rows: list[dict], dry_run: bool) -> Counter:
    """Run the rule on the rows and write each changed link in one ``CASE`` UPDATE."""
    changes: Counter = Counter()
    flags: dict[int | None, bool] = {}
    panel = _existing_user_ids(cur, sorted({i for r in rows if (i := _panel_user_id(r["requester_key"]))}))
    by_email = _email_user_ids(cur, sorted({r["requester_email"] for r in rows if r["requester_email"]}), lock=False)
    mapped = _mapped_user_ids(cur, sorted({r["requester_key"] for r in rows if r["requester_key"]}), lock=False)
    updates: dict[int, int | None] = {}
    for r in rows:
        view = r["agent_view_id"]
        if view not in flags:
            flags[view] = link_enabled(cur.connection, view)
        panel_id = _panel_user_id(r["requester_key"])
        new = decide(r["requester_key"], r["requester_email"], r["requester_trust"], link_on=flags[view],
                     panel_user_id=panel_id if panel_id in panel else None,
                     mapped_user_id=mapped.get(r["requester_key"]),
                     email_user_id=by_email.get(r["requester_email"]))
        changes[(r["source"], r["requester_user_id"], new)] += 1
        if new != r["requester_user_id"]:
            updates[r["id"]] = new
    if updates and not dry_run:
        ids = list(updates)
        cur.execute("UPDATE job SET requester_user_id = CASE id " + " ".join(["WHEN %s THEN %s"] * len(ids))
                    + f" END WHERE id IN ({','.join(['%s'] * len(ids))})",
                    (*[v for i in ids for v in (i, updates[i])], *ids))
    return changes


def _counts(changes: Counter) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for (source, old, new), n in changes.items():
        row = out.setdefault(source, {"linked": 0, "unlinked": 0, "unchanged": 0})
        row["unchanged" if old == new else "unlinked" if new is None else "linked"] += n
    return out


def relink(cur, *, keys: Sequence[str] = (), emails: Sequence[str] = (), linked_to: int | None = None,
           since: datetime | None = None, until: int | None = None, dry_run: bool = False,
           start: Cursor = (0, 0)) -> tuple[dict[str, dict[str, int]], Cursor | None]:
    """Run the rule again on one batch of the jobs the filters select (``_relink``). The caller holds
    ``identity_lock``, runs it inside ``read_committed`` and commits each batch on its own, so no transaction
    holds more than one batch of job locks. A sweep (``since``) needs ``until`` from ``sweep_top``, so it ends
    at the jobs that existed when it started. Returns the counts per ``job.source`` and the next start."""
    changes, cursor = _relink(cur, keys=keys, emails=emails, linked_to=linked_to, since=since, until=until,
                              dry_run=dry_run, start=start)
    return _counts(changes), cursor


def sweep_top(cur) -> int:
    """The last job id now, by a locking read: it waits for a publish not committed yet, so a sweep that ends
    there also covers the jobs published while it starts (PLN-3)."""
    cur.execute("SELECT id FROM job FORCE INDEX (PRIMARY) ORDER BY id DESC LIMIT 1 FOR SHARE")
    row = cur.fetchone()
    return row["id"] if row else 0


def merge_counts(total: dict[str, dict[str, int]], more: dict[str, dict[str, int]]) -> None:
    for source, row in more.items():
        into = total.setdefault(source, {"linked": 0, "unlinked": 0, "unchanged": 0})
        for name, n in row.items():
            into[name] += n


def _queue(cur, *, keys: Sequence[str] = (), emails: Sequence[str] = (), linked_to: int | None = None) -> int:
    cur.execute("INSERT INTO identity_relink (`keys`, emails, linked_to, next_try_at)"
                " VALUES (%s, %s, %s, NOW() + INTERVAL 60 SECOND)",
                (json.dumps(list(keys)), json.dumps(list(emails)), linked_to))
    return cur.lastrowid


def _save(cur, queued: int, cursor: Cursor | None) -> None:
    """Keep a queued relink's progress in the same commit as its batch; drop the row with the last batch."""
    if cursor is None:
        cur.execute("DELETE FROM identity_relink WHERE id = %s", (queued,))
    else:
        cur.execute("UPDATE identity_relink SET value_no = %s, last_job_id = %s WHERE id = %s", (*cursor, queued))


def _second(conn, kind: str, user_id: int | None, queued: int, targets: dict) -> Counter:
    """T2: relink the targets one batch per commit (``_save``). A failure leaves the row, with its progress,
    for the cron job; the answer still counts the batches that committed (plan § T2 fails)."""
    changes: Counter = Counter()
    cursor: Cursor | None = (0, 0)
    try:
        with read_committed(conn):
            while cursor is not None:
                conn.begin()
                try:
                    with conn.cursor() as cur:
                        batch, cursor = _relink(cur, **targets, start=cursor)
                        _save(cur, queued, cursor)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                changes.update(batch)
    except Exception:
        logger.warning("identity relink failed: kind=%s user_id=%s", kind, user_id)
    return changes


class Writer:
    """What one identity writer queued in its T1 (see ``writing``)."""

    def __init__(self, kind: str) -> None:
        self.kind, self.user_id, self.targets = kind, None, {}
        self.queued: int | None = None
        self.changes: Counter | None = None

    def queue(self, cur, user_id: int | None, **targets) -> None:
        """Inside T1: record the relink this change owes, in the change's own transaction."""
        self.user_id, self.targets, self.queued = user_id, targets, _queue(cur, **targets)


@contextmanager
def writing(conn, kind: str) -> Iterator[Writer]:
    """One identity writer. The body runs T1 (its own transaction, which calls ``Writer.queue``) and writes
    its audit line after the commit; on a clean exit T2 relinks the queued targets. All under
    ``identity_lock``, taken before the body's first read."""
    writer = Writer(kind)
    with identity_lock(conn):
        yield writer
        if writer.queued is not None:
            writer.changes = _second(conn, kind, writer.user_id, writer.queued, writer.targets)


def _gained(changes: Counter | None, user_id: int) -> int:
    return sum(n for (_, old, new), n in (changes or {}).items() if new == user_id and old != user_id)


def _lost(changes: Counter | None, user_id: int) -> int:
    return sum(n for (_, old, new), n in (changes or {}).items() if old == user_id and new != user_id)


def _identity_json(row: dict) -> dict:
    return {"id": row["id"], "requester_key": row["requester_key"], "source": source_of(row["requester_key"]),
            "created_at": row["created_at"]}


def map_identity(conn, user_id: int, requester_key: str, *, actor) -> tuple[dict, int, bool]:
    """Map a requester key to an account: ``(identity row, jobs linked, created)`` (plan § Count contract)."""
    from .account_flows import _audit
    from .accounts import AccessError, _admin_only, _in_transaction, _lock_actor_and, _require_target

    def work(cur):
        locked = _lock_actor_and(cur, actor, user_id, leaf="admin.users.edit")
        _admin_only(actor)
        target = _require_target(locked, user_id)
        if target["invited"] and not target["has_password"]:
            raise AccessError("map after the invitation is accepted", code="ACCOUNT_PENDING")
        key = valid_key(requester_key)
        created = True
        try:
            cur.execute("INSERT INTO user_identity (user_id, requester_key) VALUES (%s, %s)", (user_id, key))
        except pymysql.err.IntegrityError as exc:
            if exc.args[0] != _ER_DUP_ENTRY:
                raise
            created = False
        cur.execute("SELECT id, user_id, requester_key, created_at FROM user_identity"
                    " WHERE requester_key = %s FOR UPDATE", (key,))
        row = cur.fetchone()
        if row["user_id"] != user_id:
            raise AccessError("this requester is mapped to another user", code="IDENTITY_TAKEN")
        writer.queue(cur, user_id, keys=(key,))
        return row, created

    with writing(conn, "map") as writer:
        row, created = _in_transaction(conn, work)
        if created:
            _audit("identity_mapped", user_id, actor, identity_id=row["id"], key_sha=key_sha(row["requester_key"]))
    return _identity_json(row), _gained(writer.changes, user_id), created


def unmap_identity(conn, user_id: int, identity_id: int, *, actor) -> int:
    """Remove a mapping: the number of jobs whose link moved away from the account."""
    from .account_flows import _audit
    from .accounts import AccessError, _admin_only, _in_transaction, _lock_actor_and, _require_target

    def work(cur):
        _require_target(_lock_actor_and(cur, actor, user_id, leaf="admin.users.edit"), user_id)
        _admin_only(actor)
        cur.execute("SELECT requester_key FROM user_identity WHERE id = %s AND user_id = %s", (identity_id, user_id))
        found = cur.fetchone()
        # Lock by the unique key, then the row: the order a publish's lookup takes, so the two cannot
        # deadlock (SCL-1). The row is checked again under the lock.
        row = None
        if found is not None:
            cur.execute("SELECT id, user_id, requester_key FROM user_identity WHERE requester_key = %s FOR UPDATE",
                        (found["requester_key"],))
            row = cur.fetchone()
        if row is None or row["id"] != identity_id or row["user_id"] != user_id:
            raise AccessError("mapping not found", code="NOT_FOUND")
        cur.execute("DELETE FROM user_identity WHERE id = %s", (identity_id,))
        writer.queue(cur, user_id, keys=(row["requester_key"],))
        return row

    with writing(conn, "unmap") as writer:
        row = _in_transaction(conn, work)
        _audit("identity_unmapped", user_id, actor, identity_id=row["id"], key_sha=key_sha(row["requester_key"]))
    return _lost(writer.changes, user_id)


def _labels(cur, keys: Sequence[str]) -> dict[str, dict]:
    """``{key: {label, source}}`` from the newest job of each key, in one query."""
    if not keys:
        return {}
    marks = ",".join(["%s"] * len(keys))
    cur.execute(
        "SELECT j.requester_key, j.source, j.requester_email,"
        " JSON_UNQUOTE(JSON_EXTRACT(j.requester_meta, '$.display_name')) AS display_name"
        " FROM job j JOIN (SELECT MAX(id) AS id FROM job"
        f"  WHERE requester_key IN ({marks}) AND requester_key COLLATE utf8mb4_0900_bin IN ({marks})"
        "  GROUP BY requester_key COLLATE utf8mb4_0900_bin) newest ON newest.id = j.id", (*keys, *keys))
    return {r["requester_key"]: {"label": r["display_name"] or r["requester_email"] or r["requester_key"],
                                 "source": r["source"]} for r in cur.fetchall()}


def _check_admin_reader(cur, actor, leaf: str) -> None:
    """An admin read sees what the route check saw, again, in its own transaction: the actor is still active,
    still admin, its session is live and its role still holds ``leaf`` (SEC-7). A shared lock on the actor
    row, so a demotion committed since is seen."""
    from .accounts import _admin_only, _check_actor

    if actor is None:
        return
    cur.execute("SELECT id, role, is_active FROM `user` WHERE id = %s FOR SHARE", (actor[0],))
    row = cur.fetchone()
    _check_actor(cur, {row["id"]: row} if row else {}, actor, leaf)
    _admin_only(actor)


def list_identities(conn, user_id: int, *, actor, own: bool = False) -> list[dict]:
    """The mappings of an account. ``own``: the caller's own, key and source only (no job field: the newest
    job may be in a view the caller cannot read, SEC-7). Otherwise admin (or the CLI) only, with labels."""
    from .accounts import AccessError, _in_transaction

    if own and (actor is None or actor[0] != user_id):
        raise AccessError("not allowed", code="FORBIDDEN")

    def work(cur):
        if not own:
            _check_admin_reader(cur, actor, "admin.users")
        cur.execute("SELECT id, requester_key, created_at FROM user_identity WHERE user_id = %s ORDER BY id",
                    (user_id,))
        rows = cur.fetchall()
        if own:
            return [_identity_json(r) for r in rows]
        labels = _labels(cur, [r["requester_key"] for r in rows])
        # The newest job names label and source; with no job, the key and its prefix.
        return [{**_identity_json(r), "label": r["requester_key"], "source": source_of(r["requester_key"]),
                 **labels.get(r["requester_key"], {})} for r in rows]

    return _in_transaction(conn, work)


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def requester_options(conn, q: str, *, actor, limit: int = 50) -> list[dict]:
    """Requester keys from job history that no account maps yet, for the admin's mapping select."""
    from .accounts import _in_transaction

    q = (q or "").strip()[:255]
    search, params = "", []
    if q:
        # The columns are byte-exact (065); the search is not: it grants nothing.
        search = (" AND (j.requester_key COLLATE utf8mb4_0900_ai_ci LIKE %s"
                  " OR j.requester_email COLLATE utf8mb4_0900_ai_ci LIKE %s"
                  " OR JSON_UNQUOTE(JSON_EXTRACT(j.requester_meta, '$.display_name')) LIKE %s)")
        params = [_like(q)] * 3

    def work(cur):
        _check_admin_reader(cur, actor, "admin.users.edit")
        # ponytail: scans job rows that have a requester key (measured: 31-36 ms at 100k jobs, 2000 keys, an
        # index range on idx_job_requester_key); a requester directory table when this passes ~200 ms.
        cur.execute(
            "SELECT MAX(j.id) AS id FROM job j WHERE j.requester_key IS NOT NULL"
            # Binary, as ``valid_key`` is: "User:42" and "x:none" are keys an admin may map (BUG).
            " AND j.requester_key NOT LIKE 'user:%%' COLLATE utf8mb4_0900_bin"
            " AND j.requester_key NOT LIKE '%%:None' COLLATE utf8mb4_0900_bin"
            " AND j.requester_key NOT LIKE '%%:' COLLATE utf8mb4_0900_bin"
            # ``_mappable`` in SQL, before LIMIT, so refused keys never fill the page: no white space at an end,
            # no control character.
            " AND j.requester_key <> ''"
            " AND NOT REGEXP_LIKE(j.requester_key, %s)" + search +
            " AND NOT EXISTS (SELECT 1 FROM user_identity i"
            "  WHERE i.requester_key = j.requester_key COLLATE utf8mb4_0900_bin)"
            " GROUP BY j.requester_key COLLATE utf8mb4_0900_bin ORDER BY id DESC LIMIT %s",
            (_UNMAPPABLE, *params, max(1, min(int(limit), 200))))
        ids = [r["id"] for r in cur.fetchall()]
        if not ids:
            return []
        cur.execute(
            "SELECT requester_key, source, requester_email,"
            " JSON_UNQUOTE(JSON_EXTRACT(requester_meta, '$.display_name')) AS display_name"
            f" FROM job WHERE id IN ({','.join(['%s'] * len(ids))}) ORDER BY id DESC", tuple(ids))
        # Only a key that ``valid_key`` keeps as it is: a picked "jira:k " would be saved as "jira:k" and map
        # another requester (SEC-7).
        return [{"requester_key": r["requester_key"], "source": source_of(r["requester_key"]),
                 "label": r["display_name"] or r["requester_email"] or r["requester_key"]} for r in cur.fetchall()
                if _mappable(r["requester_key"])]

    return _in_transaction(conn, work)


def relink_pending(conn, *, dry_run: bool = False, budget: int = PENDING_BATCHES) -> dict[str, dict[str, int]]:
    """The cron repair: finish the relinks that an identity writer queued and did not finish (T2 failed or
    the process died). One batch per transaction, under the named lock; progress is saved with each batch.
    A row that fails waits 5 minutes and never blocks the next row."""
    total: dict[str, dict[str, int]] = {}
    if dry_run:
        with conn.cursor() as cur:
            cur.execute("SELECT id, `keys`, emails, linked_to, value_no, last_job_id FROM identity_relink"
                        " WHERE next_try_at <= NOW() ORDER BY next_try_at, id LIMIT %s", (max(budget, 0),))
            rows = cur.fetchall()
        conn.rollback()
        for row in rows:
            if budget <= 0:
                break
            cursor: Cursor | None = (row["value_no"], row["last_job_id"])
            while cursor is not None and budget > 0:
                budget -= 1
                with identity_lock(conn), read_committed(conn):
                    conn.begin()
                    try:
                        with conn.cursor() as cur:
                            counts, cursor = relink(cur, **_targets(row), dry_run=True, start=cursor)
                    finally:
                        conn.rollback()
                merge_counts(total, counts)
        return total
    while budget > 0:
        budget -= 1
        with identity_lock(conn), read_committed(conn):
            conn.begin()
            row = None
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT id, `keys`, emails, linked_to, value_no, last_job_id FROM identity_relink"
                                " WHERE next_try_at <= NOW() ORDER BY next_try_at, id LIMIT 1 FOR UPDATE")
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        return total
                    counts, cursor = relink(cur, **_targets(row), start=(row["value_no"], row["last_job_id"]))
                    _save(cur, row["id"], cursor)
                conn.commit()
                merge_counts(total, counts)
            except Exception:
                conn.rollback()
                if row is None:
                    raise
                with conn.cursor() as cur:
                    cur.execute("UPDATE identity_relink SET next_try_at = NOW() + INTERVAL 5 MINUTE WHERE id = %s",
                                (row["id"],))
                conn.commit()
                logger.warning("identity relink failed: queued row %s, retry in 5 minutes", row["id"])
    return total


def _json_list(value) -> list:
    return json.loads(value) if isinstance(value, str | bytes) else (value or [])


def _targets(row: dict) -> dict:
    return {"keys": tuple(_json_list(row["keys"])), "emails": tuple(_json_list(row["emails"])),
            "linked_to": row["linked_to"]}
