"""Conversations, their messages, and the §4.1 submission contract.

Two things carry the weight here:

* **One reach gate.** `load_visible` is the single place a read resolves a conversation,
  so §9's "losing access hides the thread from the next request" is true for every read
  route at once, and a scope the caller cannot reach is `None` — which every route renders
  as 404, never 403.
* **Two commits, never one.** A message is inserted `pending` and committed BEFORE the job
  is published, then advanced to `published` with the job id. A single transaction around
  an insert and an external publish would either announce a job that rolled back or lose a
  job nobody is waiting on. The cost is a `pending` row after a crash, which
  `complete_pending` finishes - idempotently, because the idempotency key is derived from
  the message id and not from the attempt.
"""
from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime
from pathlib import Path

import pymysql

from agento.framework import uploads
from agento.framework.access import identity
from agento.framework.access.accounts import User, can_reach, get_user, has_operation, scope_is_active
from agento.framework.artifacts_dir import attachments_delivered
from agento.framework.channels.registry import get_channel
from agento.framework.events import (
    ConversationArchivedEvent,
    ConversationCreatedEvent,
    ConversationDeletedEvent,
    ConversationMessageEvent,
    ConversationReactivatedEvent,
    ConversationUnblockedEvent,
)
from agento.framework.job_models import TERMINAL_STATUSES, JobRequester, RequesterTrust
from agento.framework.job_types import resolve_job_type
from agento.framework.publish_service import publish_job
from agento.framework.threads import ensure_thread

logger = logging.getLogger(__name__)


def attachment_names(value: object) -> list[str]:
    """The file names a message carried, for a reader. Never the paths behind them."""
    raw = uploads.descriptor_json(value)
    return [f["as"] for f in json.loads(raw)["files"]] if raw else []


MODULE_DIR = Path(__file__).resolve().parent.parent
JOB_TYPE = "conversation"
FOLLOWUP_JOB_TYPE = "followup"
SOURCE = "conversation"
PANEL_CHANNEL = "panel"   # conversation.channel of a panel thread; any other value is a channel thread
MAX_CLIENT_MESSAGE_ID = 128
MAX_TITLE = 255          # the `conversation.title` column
# The owner list has no pagination and one LIMIT, so pinned-first ordering could hide every
# new thread. The cap, with the `+ MAX_PINNED` the list asks for, keeps a full page of
# unpinned rows reachable whatever the pin count.
MAX_PINNED = 50


def iso(value: datetime | None) -> str | None:
    """A UTC time for the client. Always six fraction digits, so the panel orders events by
    a string compare (`isoformat()` drops the fraction when it is zero)."""
    return None if value is None else value.isoformat(timespec="microseconds") + "Z"


class SubmissionError(ValueError):
    """A refused submission. `status` is what the route answers."""

    def __init__(self, status: int, message: str, *, code: str | None = None, params: dict | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.params = status, code, params


def config(conn, path: str) -> int:
    """One `conversation/<path>` value, through the framework's own 3-level fallback."""
    from agento.framework.config_resolver import (
        load_db_overrides,
        read_config_defaults,
        resolve_field,
    )

    schema = json.loads((MODULE_DIR / "system.json").read_text())[path]
    return int(resolve_field("conversation", path, schema,
                             read_config_defaults(MODULE_DIR), load_db_overrides(conn)).value)


# --- the channel seam (framework/channels/base.py, docs/architecture/conversation-access.md)

def _seam(channel_name: str, member: str):
    """The channel's optional seam member, None when it has none, or False when the channel
    is unknown (its module is disabled or gone): the caller then grants nothing (SEC-9)."""
    try:
        channel = get_channel(channel_name)
    except ValueError:
        return False
    # Optional members, not Protocol members, so an out-of-tree channel without them keeps
    # loading (CODE-3): a channel without one has no opinion.
    return getattr(channel, member, None)


def channel_known(name: str) -> bool:
    """Is the channel registered in this process (its module enabled)?"""
    return _seam(name, "name") is not False


def channel_access(conn, user: User | None, conversation: dict, mode: str) -> bool | None:
    """The channel's answer for one conversation: True, False, or None ("no opinion").

    An unknown channel, or a member that raises, is False: it grants no read or write and
    allows no delete (SEC-9). `user` is None for a system delete (retention)."""
    member = _seam(conversation["channel"], "conversation_access")
    if member is None or member is False:
        return member
    try:
        return member(conn, user, conversation, mode)
    except Exception as exc:
        logger.warning("conversation_access failed: channel=%s conversation=%s mode=%s %s",
                       conversation["channel"], conversation["id"], mode,
                       type(exc).__name__)
        return False


def _conversation_owner(cur, channel_name: str, reference_id: str | None
                        ) -> tuple[int | None, str] | None:
    """`(user_id, title)` the channel gives a new conversation, or None (ownerless). A
    failing channel must not break the run's mint: it gets an ownerless conversation."""
    member = _seam(channel_name, "conversation_owner") if reference_id else None
    if not member:
        return None
    try:
        answer = member(cur, reference_id)
        if answer is None:
            return None
        owner_id, title = answer
        if owner_id is not None:
            # A gone user would fail the insert's FK and with it the run's mint.
            cur.execute("SELECT 1 FROM `user` WHERE id = %s", (owner_id,))
            if cur.fetchone() is None:
                return None
        return owner_id, str(title)
    except Exception as exc:
        logger.warning("conversation_owner failed: channel=%s %s", channel_name,
                       type(exc).__name__)
        return None


# --- reads -----------------------------------------------------------------

_FROM = "FROM conversation c LEFT JOIN agent_view v ON v.id = c.agent_view_id "
_SELECT = "SELECT c.*, v.workspace_id " + _FROM


def _linked(conn, row: dict, user: User) -> bool:
    """Has the thread a job of the conversation's view whose requester is linked to this user now
    (`identity.LINK_CURRENT`)?
    A list query gives it as `row["linked"]`; one row (show) reads it here."""
    if "linked" in row:
        return bool(row["linked"])
    if row["thread_id"] is None:
        return False
    with conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM job j WHERE j.thread_id = %(thread)s"
                    " AND j.agent_view_id = %(view)s AND " + identity.LINK_CURRENT + ") AS linked",
                    {"thread": row["thread_id"], "view": row["agent_view_id"], **identity.link_params(user)})
        return bool(cur.fetchone()["linked"])


def _link_on(conn, agent_view_id: int, flags: dict | None) -> bool:
    if flags is None:
        return identity.link_enabled(conn, agent_view_id)
    if agent_view_id not in flags:
        flags[agent_view_id] = identity.link_enabled(conn, agent_view_id)
    return flags[agent_view_id]


def _may_read(conn, row: dict, user: User, flags: dict | None) -> bool:
    """The non-owner, non-admin half of the gate: a channel share, else a linked requester.

    The channel decides first. Its False (a refused share, a disabled channel, a failing seam) is never
    overridden by a link (SEC-9), and a channel that has `conversation_access` decides read alone. Only
    a channel without that member ("no opinion") lets a link grant read, and only where the view has
    `identity/link_requesters` on."""
    if row["channel"] == PANEL_CHANNEL or row["agent_view_id"] is None:
        return False
    access = channel_access(conn, user, row, "read")
    if access is True:
        return True
    if access is False or _seam(row["channel"], "conversation_access") is not None:
        return False
    return _linked(conn, row, user) and _link_on(conn, row["agent_view_id"], flags)


def _reachable(conn, row: dict, user: User, *, scopes: dict | None = None,
               flags: dict | None = None) -> bool:
    """Owner (or admin, or a reader the channel grants), reach over the row's scope, and
    that scope still active.

    A channel conversation may be shared: its channel answers `conversation_access(...,
    "read")` for a caller who is neither the owner nor an admin. Only True passes, and only
    with a view to check reach on; the panel channel is never asked. A channel with no such
    member lets a linked requester read (`_may_read`).

    A conversation whose `agent_view_id` is NULL lost its view to a delete (§3.2's
    `ON DELETE SET NULL`). There is no scope left to reach or to deactivate, so it stays
    readable to its owner - that is the delete case, and it is not the deactivation case.

    `scopes` is a per-call memo of the scope half of the gate: the answer depends on the
    agent_view alone, and a page of one user's threads is a handful of distinct views. It
    keeps this the ONE gate while a list costs a query per view instead of per row (CODE-8).
    """
    if row["user_id"] != user.id and user.role != "admin" and not _may_read(conn, row, user, flags):
        return False
    if row["agent_view_id"] is None:
        return True
    if scopes is not None and row["agent_view_id"] in scopes:
        return scopes[row["agent_view_id"]]
    allowed = (
        can_reach(conn, user, workspace_id=row["workspace_id"], agent_view_id=row["agent_view_id"])
        and scope_is_active(conn, row["agent_view_id"])
    )
    if scopes is not None:
        scopes[row["agent_view_id"]] = allowed
    return allowed


def load_visible(conn, *, conversation_id: int, user: User) -> dict | None:
    """The conversation this caller may read right now, or None."""
    with conn.cursor() as cur:
        cur.execute(_SELECT + "WHERE c.id = %s", (conversation_id,))
        row = cur.fetchone()
    if row is None:
        return None
    return row if _reachable(conn, row, user) else None


_LIVE = ("EXISTS (SELECT 1 FROM execution e WHERE e.conversation_id = c.id "
         "AND e.status = 'running') AS live ")


def channel_cursor(row: dict) -> str:
    """The keyset position of a channel-list row: pass it back as `before` for the next page."""
    return f"{row['activity_ts']}:{row['id']}"


def list_visible(conn, *, user: User, limit: int, channels: bool = False,
                 channel: str | None = None, before: tuple[int, int] | None = None) -> list[dict]:
    """The caller's conversations, newest first, filtered by the same gate.

    `channels` lists the channel threads (`channel` not the panel's) instead, newest
    activity first. They are admin-only (E9 §3.6): a non-admin is answered an empty list
    before any query; an owned or shared channel thread reaches its user through "mine" or
    `list_shared`. `before`
    is the `(activity_ts, id)` of the last row of the previous page (keyset, E9 §3.7).

    ponytail: the reach check is per row (up to `history/page_size` rows), not folded into
    the SQL, so there is one gate and not a second copy of it in a WHERE clause. The scope
    half of it is memoized per agent_view for the call, so the page costs one pair of reach
    queries per distinct view and not per row.
    """
    select = "SELECT c.*, v.workspace_id, " + _LIVE + _FROM
    if channels:
        if user.role != "admin":
            return []
        select = ("SELECT c.*, v.workspace_id, UNIX_TIMESTAMP(COALESCE(c.last_activity_at, "
                  "c.created_at)) AS activity_ts, " + _LIVE + _FROM)
        where, params = "WHERE c.channel <> %s AND c.status = 'active' ", [PANEL_CHANNEL]
        if channel:
            where += "AND c.channel = %s "
            params.append(channel)
        if before is not None:
            where += ("AND (COALESCE(c.last_activity_at, c.created_at), c.id) "
                      "< (FROM_UNIXTIME(%s), %s) ")
            params.extend(before)
        order = "ORDER BY COALESCE(c.last_activity_at, c.created_at) DESC, c.id DESC "
    else:
        return _list_mine(conn, user, limit + MAX_PINNED)
    with conn.cursor() as cur:
        cur.execute(select + where + order + "LIMIT %s", (*params, limit))
        rows = list(cur.fetchall())
    scopes: dict[int, bool] = {}
    return [r for r in rows if _reachable(conn, r, user, scopes=scopes)]


# Only a job of the conversation's own view counts: a sub-agent job of another view may share the thread, and
# its requester must not reach a conversation of a view whose flag and reach were never checked for it (SEC-7).
_LINKED_THREADS = ("c.thread_id IN (SELECT j.thread_id FROM job j WHERE j.agent_view_id = c.agent_view_id AND "
                   + identity.LINK_CURRENT + ")")


def _linked_scope(conn, user: User, scopes: dict, flags: dict) -> tuple[list[int], list[str]]:
    """The views and channels where the caller's linked threads may show: reached, active, the
    flag on, and a channel with no `conversation_access` member. Computed before the list query, so
    its LIMIT counts only rows the gate keeps; the cost follows the caller's linked views."""
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT c.agent_view_id, c.channel, v.workspace_id FROM conversation c "
                    "JOIN agent_view v ON v.id = c.agent_view_id JOIN workspace w ON w.id = v.workspace_id "
                    "WHERE c.status = 'active' AND c.channel <> %(panel)s AND v.is_active = 1 "
                    "AND w.is_active = 1 AND " + _LINKED_THREADS,
                    {"panel": PANEL_CHANNEL, **identity.link_params(user)})
        pairs = cur.fetchall()
    views, channels = set(), set()
    for pair in pairs:
        view = pair["agent_view_id"]
        if _seam(pair["channel"], "conversation_access") is not None:
            continue
        if view not in scopes:  # the SQL above checked the active half of the scope
            scopes[view] = can_reach(conn, user, workspace_id=pair["workspace_id"], agent_view_id=view)
        if scopes[view] and _link_on(conn, view, flags):
            views.add(view)
            channels.add(pair["channel"])
    return sorted(views), sorted(channels)


def _list_mine(conn, user: User, limit: int) -> list[dict]:
    """The caller's own threads and the channel threads linked to them, pinned first (own pins
    only), then by activity. `owned` / `linked` tell the two branches apart for the gate."""
    scopes: dict[int, bool] = {}
    flags: dict[int, bool] = {}
    views, channels = _linked_scope(conn, user, scopes, flags)
    params: dict = {**identity.link_params(user), "panel": PANEL_CHANNEL, "limit": limit}
    sql = ("SELECT c.*, v.workspace_id, " + _LIVE + ", c.pinned_at AS sort_pin, 1 AS owned, 0 AS linked "
           + _FROM + "WHERE c.user_id = %(me)s AND c.status = 'active' ")
    if views:
        params.update({f"v{i}": v for i, v in enumerate(views)})
        params.update({f"c{i}": c for i, c in enumerate(channels)})
        sql += ("UNION ALL SELECT c.*, v.workspace_id, " + _LIVE + ", NULL, 0, 1 " + _FROM
                + "WHERE c.status = 'active' AND c.channel <> %(panel)s "
                "AND NOT c.user_id <=> %(me)s "  # not the caller's own: the owner branch has those
                f"AND c.agent_view_id IN ({', '.join(f'%(v{i})s' for i in range(len(views)))}) "
                f"AND c.channel IN ({', '.join(f'%(c{i})s' for i in range(len(channels)))}) "
                "AND " + _LINKED_THREADS + " ")
    sql += "ORDER BY (sort_pin IS NULL), sort_pin DESC, updated_at DESC, id DESC LIMIT %(limit)s"
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = list(cur.fetchall())
    return [r for r in rows if _reachable(conn, r, user, scopes=scopes, flags=flags)]


def list_shared(conn, *, user: User, limit: int, before: int | None
                ) -> tuple[list[dict], int | None]:
    """The conversations shared with the caller (D-30), newest thread first, and the cursor
    of the next page (a thread id) or None.

    Keyset by thread id: each channel that shares (`shared_thread_ids`) gives at most
    `limit` ids below `before`; the merge keeps the newest `limit`, so a page is bounded
    whatever the number of shares (CODE-8). The cursor comes from the merged ids, before
    the reach gate drops a row, so a page of dropped rows does not end the list. The
    channels asked are the ones that own a conversation: a share with none shows nothing.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT channel FROM conversation WHERE channel <> %s",
                    (PANEL_CHANNEL,))
        names = [r["channel"] for r in cur.fetchall()]
    ids: set[int] = set()
    for name in names:
        member = _seam(name, "shared_thread_ids")
        if not member:
            continue
        try:
            ids.update(i for i in member(conn, user, before=before, limit=limit)
                       if before is None or i < before)
        except Exception as exc:
            logger.warning("shared_thread_ids failed: channel=%s %s", name, type(exc).__name__)
    page = sorted(ids, reverse=True)[:limit]
    if not page:
        return [], None
    with conn.cursor() as cur:
        cur.execute("SELECT c.*, v.workspace_id, " + _LIVE + _FROM
                    + f"WHERE c.thread_id IN ({','.join(['%s'] * len(page))}) "
                    "AND c.status = 'active' ORDER BY c.thread_id DESC", page)
        rows = [dict(r, linked=False) for r in cur.fetchall()]  # read by its share, never by a link
    scopes: dict[int, bool] = {}
    return ([r for r in rows if _reachable(conn, r, user, scopes=scopes)],
            page[-1] if len(page) == limit else None)


MAX_RUNS = 50
_BY_MAPPING = identity.link_by_mapping("ru.id")
_BY_EMAIL = identity.link_by_email("ru.username")


def list_runs(conn, *, conversation_id: int) -> list[dict]:
    """The thread's runs, newest first. Harness, provider and credential are the attempt's own
    (written at mint); the model is the one the CLI reported, else the configured one. A
    sub-agent's run (`depth` > 0) names its parent job and its view, which may be another
    view than the conversation's. `tool_risk` is for an admin reader only (routes.py)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT e.execution_id, e.job_id, e.attempt, e.status, e.started_at, "
            "       e.finished_at, j.type, COALESCE(e.harness, j.agent_type) AS harness, "
            "       COALESCE(e.provider, j.provider) AS provider, "
            "       COALESCE(j.model, e.model) AS model, c.label AS credential, "
            "       j.input_tokens, j.output_tokens, j.parent_job_id, j.depth, j.resume_job_id, "
            "       v.code AS agent_view, e.tool_risk, "
            # The parts of the requester label (identity.show_requester): a stale link (a rename or an unmap
            # whose relink is pending, the flag off) names whoever holds that id now, so the label checks the
            # whole rule again (SEC-7).
            "       j.requester_key, j.agent_view_id AS job_view, cv.agent_view_id AS conversation_view, ru.username, "
            "       " + _BY_MAPPING + " AS by_mapping, " + _BY_EMAIL + " AS by_email, "
            "       CASE WHEN JSON_TYPE(j.requester_meta->'$.display_name') = 'STRING' "
            "         THEN j.requester_meta->>'$.display_name' END AS display_name "
            "FROM execution e LEFT JOIN job j ON j.id = e.job_id "
            "LEFT JOIN `user` ru ON ru.id = j.requester_user_id "
            "LEFT JOIN credential c ON c.id = e.credential_id "
            "LEFT JOIN agent_view v ON v.id = j.agent_view_id "
            "LEFT JOIN conversation cv ON cv.id = e.conversation_id "
            "WHERE e.conversation_id = %s ORDER BY e.started_at DESC, e.id DESC LIMIT %s",
            (conversation_id, MAX_RUNS))
        rows = list(cur.fetchall())
    flags: dict = {}
    parts = ("requester_key", "job_view", "conversation_view", "username", "by_mapping", "by_email", "display_name")
    return [{**{k: v for k, v in r.items() if k not in parts}, "requester": identity.show_requester(conn, r, flags)}
            for r in rows]


def tool_risk(value: object) -> dict | None:
    """The run's stored assessment; None for a run from before it (or a value not an object)."""
    if isinstance(value, bytes | str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def list_subagent_jobs(conn, *, thread_id: int) -> list[dict]:
    """The thread's sub-agent jobs (`depth` > 0), newest first: the rail's tree. A queued
    job has no execution yet, so this reads `job`, not the runs."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, parent_job_id, depth, status FROM job "
                    "WHERE thread_id = %s AND depth > 0 ORDER BY id DESC LIMIT %s",
                    (thread_id, MAX_RUNS))
        return list(cur.fetchall())


def is_live(conn, *, conversation_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM execution WHERE conversation_id = %s "
                    "AND status = 'running' LIMIT 1", (conversation_id,))
        return cur.fetchone() is not None


def list_messages(conn, *, conversation_id: int, limit: int) -> list[dict]:
    """The thread's messages, each carrying whether its turn is blocked and why.

    The join is LEFT: an assistant row has no job, and a user row outlives its job (jobs are
    pruned on their own schedule). A reader must be able to tell "waiting" from "stuck",
    which is the whole point of §4.5 - a thread only a database edit could free would be
    indistinguishable from a slow agent. Time order: an imported answer is older than a
    native one with a lower id.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT m.id, m.role, m.content, m.uploads, m.client_message_id, m.job_id, m.job_state, "
            "       m.created_at, j.status AS job_status, j.session_id, j.error_class, au.username AS author "
            "FROM message m LEFT JOIN job j ON j.id = m.job_id "
            "LEFT JOIN `user` au ON au.id = m.author_user_id "
            "WHERE m.conversation_id = %s ORDER BY m.created_at, m.id LIMIT %s",
            (conversation_id, limit),
        )
        return [dict(row, blocked_reason=blocked_reason(row)) for row in cur.fetchall()]


# One page of replay can never be larger than this, whatever `history/page_size` says.
# The cursor is the contract: a client that asks for everything gets a page and the id to
# come back with, so an operator raising the page size cannot turn one request into a
# whole-thread read of a table that grows with every delta (§6.4).
MAX_EVENT_PAGE = 500


def list_events(conn, *, conversation_id: int, after_id: int, limit: int) -> list[dict]:
    """The thread's events after `after_id`, oldest first - the replay half of §6.4.

    `conversation_event.id` is the stream cursor and it is global, not per thread, so a
    caller replays with the id it last saw and never with a count.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, kind, payload, execution_id, created_at FROM conversation_event "
            "WHERE conversation_id = %s AND id > %s ORDER BY id LIMIT %s",
            (conversation_id, after_id, min(limit, MAX_EVENT_PAGE)),
        )
        return list(cur.fetchall())


def list_timeline(conn, *, conversation_id: int, before: tuple[datetime, int] | None,
                  limit: int) -> tuple[list[dict], bool, int | None]:
    """One page of events in time order, oldest first, whether older events exist, and the
    stream cursor. Keyset on `(created_at, id)`: a page never overlaps the next.

    `before` is the `(created_at, id)` of the oldest event the client holds; None is the
    newest page. The newest page's cursor is the thread's highest id, not the page's: an
    imported event has a high id and an old time, and every event at or below the cursor is
    on this page or older than it, so the stream never sends one that is not in its place.
    """
    limit = max(1, min(limit, MAX_EVENT_PAGE))
    newest_id = None
    with conn.cursor() as cur:
        if before is None:
            cur.execute("SELECT MAX(id) AS newest FROM conversation_event "
                        "WHERE conversation_id = %s", (conversation_id,))
            newest_id = (cur.fetchone() or {}).get("newest")
            if newest_id is None:
                return [], False, None
            where, args = "id <= %s", [newest_id]
        else:
            where, args = "(created_at < %s OR (created_at = %s AND id < %s))", \
                [before[0], before[0], before[1]]
        cur.execute(
            "SELECT id, kind, payload, execution_id, created_at FROM conversation_event "
            f"WHERE conversation_id = %s AND {where} "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            [conversation_id, *args, limit + 1])
        rows = list(cur.fetchall())
    return rows[:limit][::-1], len(rows) > limit, newest_id


def event_anchor(conn, *, conversation_id: int, event_id: int) -> tuple[datetime, int] | None:
    """The `(created_at, id)` of one event of the thread, or None when it is gone."""
    with conn.cursor() as cur:
        cur.execute("SELECT created_at FROM conversation_event "
                    "WHERE id = %s AND conversation_id = %s", (event_id, conversation_id))
        row = cur.fetchone()
    return None if row is None else (row["created_at"], event_id)


# --- the client shape of an event (E9 §3.6) ----------------------------------

# Tool payloads can carry customer data from tools a panel user holds no grant on, so they
# are run details: admin, or a role granted `conversation.run_details` on the thread's
# scope, as are the trigger prompt and the raw text of an `error` event. The tool name, the
# call id and the error flag stay for everyone.
RUN_DETAILS = "conversation.run_details"
CHANNEL_WRITE = "conversation.channel_write"
_RUN_DETAIL_DATA = ("input", "output")
# Which view a run ran in (a sub-agent may run in another view) and which session it resumed
# are run details too; `parent_job_id` and `depth` stay, so every reader sees the nesting.
_RUN_DETAIL_STARTED = ("agent_view", "resume_job_id")
_PROMPTED = ("run.started", "run.finished")


def can_see_run_details(conn, user: User, conversation: dict) -> bool:
    """Admin always; another role only with the `conversation.run_details` grant on the
    thread's workspace or view (the Magento ACL pattern: the module declares the resource)."""
    if user.role == "admin":
        return True
    if conversation["agent_view_id"] is None:
        return False
    return has_operation(conn, user.role, RUN_DETAILS, conversation["workspace_id"],
                         conversation["agent_view_id"])


def can_write_channel(conn, user: User, conversation: dict) -> bool:
    """Admin always; another role only with the `conversation.channel_write` grant on the
    thread's workspace or view. A channel thread mirrors an external system, so posting
    into it speaks to a customer - a plain `user` does not get that by reading the thread.
    The channel may also grant it (`conversation_access(..., "write")`, D-29)."""
    if user.role == "admin" or channel_access(conn, user, conversation, "write") is True:
        return True
    if conversation["agent_view_id"] is None:
        return False
    return has_operation(conn, user.role, CHANNEL_WRITE, conversation["workspace_id"],
                         conversation["agent_view_id"])


def write_refusal(conn, user: User, conversation: dict) -> SubmissionError | None:
    """What refuses a post or a regenerate into this thread, or None (CLS-1: one gate).

    A channel thread mirrors an external task: a post continues it as a follow-up, so it
    needs the channel write right and something to reply to. A view that is gone leaves
    readable history with nothing left to run the turn on. The route asks first, and
    `submit_message` asks again under the locks (SEC-7)."""
    if conversation["channel"] != PANEL_CHANNEL:
        if not can_write_channel(conn, user, conversation):
            return SubmissionError(403, "forbidden", code="FORBIDDEN")
        if not conversation["external_ref"]:
            return SubmissionError(409, "read_only", code="CONVERSATION_READ_ONLY")
    if conversation["agent_view_id"] is None:
        return SubmissionError(404, "not found", code="NOT_FOUND")
    return None


def _recheck_writer(conn, cur, writer: User, seen: dict) -> None:
    """The route's read and write checks, again, on fresh rows (SEC-7). They ran before any
    lock, and a share, an owner, a role or a grant can change between the two.

    The rollback ends the route's REPEATABLE READ snapshot. The channel's lock comes next,
    before any plain read, so the reads after it see every commit made before it: a channel
    that grants a write from its own rows (a schedule's share or owner) locks them, and its
    writes that take the right away serialize with this post. Lock order (SCL-1): the
    channel's rows, then the poster's user row (shared), then the conversation row (the
    caller takes it after this). The message's author key locks the user row at the INSERT
    anyway; taking it here, before the conversation, keeps the order a pin uses (user, then
    conversation), so a post and a pin of one owner cannot close a cycle."""
    conn.rollback()
    if seen["channel"] != PANEL_CHANNEL:
        lock = _seam(seen["channel"], "conversation_lock")
        if lock:  # False (unknown channel): `write_refusal` below refuses
            try:
                lock(cur, seen)
            except Exception as exc:  # a member that raises grants nothing (SEC-9)
                logger.warning("conversation_lock failed: channel=%s conversation=%s %s",
                               seen["channel"], seen["id"], type(exc).__name__)
                raise SubmissionError(403, "forbidden", code="FORBIDDEN") from None
    cur.execute("SELECT id FROM `user` WHERE id = %s FOR SHARE", (writer.id,))
    fresh = get_user(conn, writer.id)
    row = (load_visible(conn, conversation_id=seen["id"], user=fresh)
           if fresh is not None and fresh.is_active else None)
    if row is None:
        raise SubmissionError(404, "not found", code="NOT_FOUND")
    refusal = write_refusal(conn, fresh, row)
    if refusal is not None:
        raise refusal


def project_events(conn, rows: list[dict], user: User, conversation: dict) -> list[dict]:
    """The ONE client shape of an event, for the timeline, the replay and the stream.

    Batch reads, one query per page each (CODE-8): the text of `message.created`, and the
    trigger prompt of `run.started` and `run.finished` (run details only). The consumer writes
    `job.prompt` in its terminal update, the transaction that also writes `run.finished`,
    so a client that already holds `run.started` reads the prompt from `run.finished`.
    """
    def payload_of(row: dict) -> dict:
        payload = row["payload"]
        return dict(json.loads(payload) if isinstance(payload, str) else payload or {})

    payloads = [payload_of(r) for r in rows]
    message_ids = {p["message_id"] for r, p in zip(rows, payloads, strict=True)
                   if r["kind"] == "message.created" and p.get("message_id")}
    contents: dict[int, str] = {}
    attached: dict[int, list[str]] = {}
    if message_ids:
        with conn.cursor() as cur:
            cur.execute("SELECT id, content, uploads FROM message WHERE id IN "
                        f"({','.join(['%s'] * len(message_ids))})", list(message_ids))
            rows_by_id = {m["id"]: m for m in cur.fetchall()}
        contents = {i: m["content"] for i, m in rows_by_id.items()}
        # The names only: what the reader needs is "this message carried these files", and
        # the staging path behind them is nobody's business (SEC-9).
        attached = {i: attachment_names(m["uploads"]) for i, m in rows_by_id.items()}
    details = can_see_run_details(conn, user, conversation)
    job_ids = {p["job_id"] for r, p in zip(rows, payloads, strict=True)
               if details and r["kind"] in _PROMPTED and p.get("job_id")}
    prompts: dict[int, str] = {}
    if job_ids:
        from .finalizer import truncate_utf8

        cap = config(conn, "limits/max_message_bytes")
        with conn.cursor() as cur:
            cur.execute("SELECT id, prompt FROM job WHERE id IN "
                        f"({','.join(['%s'] * len(job_ids))})", list(job_ids))
            prompts = {j["id"]: truncate_utf8(j["prompt"], cap)
                       for j in cur.fetchall() if j["prompt"]}

    out = []
    for row, payload in zip(rows, payloads, strict=True):
        if row["kind"] == "message.created" and payload.get("message_id") in contents:
            payload["content"] = contents[payload["message_id"]]
            if attached.get(payload["message_id"]):
                payload["attachments"] = attached[payload["message_id"]]
        if row["kind"] in _PROMPTED and payload.get("job_id") in prompts:
            payload["prompt"] = prompts[payload["job_id"]]
        if not details and isinstance(payload.get("data"), dict):
            payload["data"] = {k: v for k, v in payload["data"].items()
                               if k not in _RUN_DETAIL_DATA}
        if not details and row["kind"] == "run.started":
            for key in _RUN_DETAIL_STARTED:
                payload.pop(key, None)
        if not details and row["kind"] == "error":
            payload["text"] = None          # the raw harness error is a run detail (U4)
        created = row.get("created_at")
        out.append({"id": row["id"], "kind": row["kind"], "execution_id": row["execution_id"],
                    "payload": payload,
                    "created_at": iso(created)})
    return out


def blocked_reason(message: dict) -> str | None:
    """Why this turn cannot finish on its own, or None.

    `paused_unrecoverable` is §5.3's trap: `resume_job()` refuses a paused job with no
    session for ever, and §4.4 then defers every later turn of the thread. `paused` is the
    ordinary case, which an operator can resume.
    """
    if message.get("job_state") != "published" or message.get("job_status") != "PAUSED":
        return None
    return "paused" if message.get("session_id") else "paused_unrecoverable"


# --- writes ----------------------------------------------------------------

def _dispatch(name: str, event: object) -> None:
    """Announce a committed state change. Every one of these is dispatched AFTER its
    commit: an observer is a fail-open reaction (F22) and must never sit inside the
    transaction whose durability the thread depends on."""
    from agento.framework.event_manager import get_event_manager

    get_event_manager().dispatch(name, event)


def panel_thread_ref(conversation_id: int) -> str:
    """The thread ref of a panel conversation: every turn of it is one thread."""
    return f"{SOURCE}:{conversation_id}"


def create_conversation(conn, *, user_id: int, agent_view_id: int | None, title: str | None) -> int:
    """A panel conversation and its thread, in one transaction (a conversation is 1:1 with
    a thread, so no turn can be published before the conversation has one)."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conversation (user_id, agent_view_id, title) VALUES (%s, %s, %s)",
            (user_id, agent_view_id, title),
        )
        conversation_id = cur.lastrowid
        thread_id = ensure_thread(cur, agent_view_id=agent_view_id,
                                  ref=panel_thread_ref(conversation_id))
        cur.execute("UPDATE conversation SET thread_id = %s WHERE id = %s",
                    (thread_id, conversation_id))
    conn.commit()
    _dispatch("conversation_create_after", ConversationCreatedEvent(
        conversation_id=conversation_id, agent_view_id=agent_view_id, user_id=user_id))
    return conversation_id


def set_pinned(conn, conversation_id: int, *, user_id: int, pinned: bool) -> None:
    update_thread(conn, conversation_id, user_id=user_id, pinned=pinned)


KEEP = object()


def update_thread(conn, conversation_id: int, *, user_id: int,
                  title: str | None | object = KEEP, pinned: bool | None = None) -> None:
    """The ONE write behind `PATCH`: the title and the pin land in ONE transaction.

    Two writes meant a refused pin (409) could leave a renamed thread behind: the rename had
    already committed. One transaction, after every field is validated, is what makes the
    response and the row agree.

    The cap is an aggregate over the user's rows, so the thread's own row lock cannot hold it:
    two pins of DIFFERENT threads lock different rows and both commit from 49. The `user` row
    is the one row every pin of this user contends on. Lock order (SCL-1): the user row, then
    the conversation rows. The posting path keeps the same order: the channel's rows
    (`conversation_lock`), then the poster's user row (shared, which the message's author
    key needs at the INSERT anyway), then the conversation row, so there is no cycle.

    The count must be a LOCKING read. The caller's transaction already read the thread (the
    reach gate), so under REPEATABLE READ a plain `SELECT COUNT(*)` answers from that older
    snapshot and two requests both count 49 even though the lock serializes them.
    """
    with conn.cursor() as cur:
        if pinned:
            cur.execute("SELECT id FROM `user` WHERE id = %s FOR UPDATE", (user_id,))
            cur.execute("SELECT id FROM conversation "
                        "WHERE user_id = %s AND status = 'active' AND pinned_at IS NOT NULL "
                        "AND id <> %s FOR UPDATE", (user_id, conversation_id))
            if len(cur.fetchall()) >= MAX_PINNED:
                conn.rollback()
                raise SubmissionError(409, f"at most {MAX_PINNED} pinned conversations",
                                      code="PIN_LIMIT", params={"max": MAX_PINNED})
        # SEC-7: the route checked the owner before any lock; an owner change since refuses.
        cur.execute("SELECT user_id FROM conversation WHERE id = %s FOR UPDATE", (conversation_id,))
        locked = cur.fetchone()
        if locked is None or locked["user_id"] != user_id:
            conn.rollback()
            raise SubmissionError(403, "forbidden", code="FORBIDDEN")
        sets, params = [], []
        if title is not KEEP:
            sets.append("title = %s")
            params.append(title)
        if pinned is not None:
            # An already-pinned thread keeps its place: a repeat pin is not a bump.
            sets.append("pinned_at = COALESCE(pinned_at, NOW())" if pinned else "pinned_at = NULL")
        if sets:
            cur.execute(f"UPDATE conversation SET {', '.join(sets)} WHERE id = %s",
                        (*params, conversation_id))
    conn.commit()


def archive(conn, conversation_id: int, *, actor_id: int | None = None,
            reason: str = "manual", owner_id: int | None = None) -> bool:
    """The ONE archive path. §10.1 retires an idle thread through this same function, so
    there is one event and not two that can drift (`reason` is what tells them apart).

    Returns True when it changed something. The UPDATE decides, not the caller: an event
    is an announcement that a transition HAPPENED, so a second archive of an already
    archived thread - or of one that is gone - announces nothing.

    ``owner_id``: the right came from owning the thread (a channel thread's owner), so the
    owner is checked again under the row lock (SEC-7); a change since refuses with 403.
    """
    with conn.cursor() as cur:
        if owner_id is not None:
            cur.execute("SELECT user_id FROM conversation WHERE id = %s FOR UPDATE", (conversation_id,))
            locked = cur.fetchone()
            if locked is None or locked["user_id"] != owner_id:
                conn.rollback()
                raise SubmissionError(403, "forbidden", code="FORBIDDEN")
        cur.execute("UPDATE conversation SET status = 'archived' WHERE id = %s "
                    "AND status <> 'archived'", (conversation_id,))
        changed = cur.rowcount == 1
    conn.commit()
    if changed:
        _dispatch("conversation_archive_after", ConversationArchivedEvent(
            conversation_id=conversation_id, actor_id=actor_id, reason=reason))
    return changed


def _reactivate_locked(cur, conversation_id: int) -> bool:
    """Revive the thread under the conversation row lock. True when it changed something.

    The lock is the whole point and is held until the CALLER commits: §10.1's archive and
    delete take the same one, so a post and a retention pass serialize instead of racing.
    A caller that commits before inserting its message would hand the archive pass the gap
    between the two, and the post would land in a thread that is archived again.
    """
    cur.execute("SELECT status FROM conversation WHERE id = %s FOR UPDATE",
                (conversation_id,))
    row = cur.fetchone()
    if row is None:
        raise SubmissionError(404, "not found", code="NOT_FOUND")
    if row["status"] == "active":
        return False
    cur.execute("UPDATE conversation SET status = 'active' WHERE id = %s", (conversation_id,))
    return True


def reactivate(conn, conversation_id: int, *, actor_id: int) -> bool:
    """The ONE reactivation path: the operator's, and §3.2's post into an archived thread.

    The post takes the same locked mutation inside its OWN transaction (`submit_message`),
    so the thread and its first new message revive together. Returns True when it changed
    something - an already-active thread is a no-op, not a second
    `conversation_reactivate_after`.
    """
    with conn.cursor() as cur:
        try:
            changed = _reactivate_locked(cur, conversation_id)
        except SubmissionError:
            conn.commit()               # release the lock the SELECT took
            raise
    conn.commit()
    if changed:
        _dispatch("conversation_reactivate_after", ConversationReactivatedEvent(
            conversation_id=conversation_id, actor_id=actor_id))
    return changed


class UnblockRefused(SubmissionError):
    """An unblock the guard refused. `status` is what the route answers."""


def unblock(conn, *, conversation_id: int, message_id: int, actor_id: int) -> bool:
    """Free a thread stuck on an unrecoverable paused turn (§4.5). True if it changed.

    TWO conditions, both required, and neither is optional:

    1. the job is `PAUSED` with no session, or the message is already terminal. Marking a
       RESUMABLE turn terminal would let the next turn run beside it when the job resumes -
       exactly what §4.4 exists to prevent.
    2. the turn's newest `execution` is no longer `running`. `PAUSED` with no session also
       holds while a stopped process is still alive (a request that timed out, or a CLI
       pause whose short wait gave up), and freeing the turn there would start the next one
       beside that process. A non-`running` execution means an acknowledging path has
       already finalized it (§5.3).

    It does NOT touch the job: the `PAUSED` row stays for an operator to inspect.
    """
    # ONE transaction, and the rows are locked in it. Reading the message, the job and
    # the newest execution in three committed steps let a resume start between them: the
    # guards would pass against a job that is RUNNING again by the time the turn is marked
    # terminal, and §4.4 would then let the next turn run beside a live one. The `job` row
    # is the same one `_issue_run_capabilities` takes `FOR UPDATE` before it mints, so a
    # claim either lands before this read or waits for this commit.
    with conn.cursor() as cur:
        cur.execute(
            "SELECT m.id, m.job_id, m.job_state, m.role, j.status AS job_status, "
            "       j.session_id "
            "FROM message m LEFT JOIN job j ON j.id = m.job_id "
            "WHERE m.id = %s AND m.conversation_id = %s FOR UPDATE",
            (message_id, conversation_id))
        message = cur.fetchone()

        refusal = None
        if message is None or message["role"] != "user":
            refusal = UnblockRefused(404, "message not found", code="MESSAGE_NOT_FOUND")
        elif message["job_state"] == "terminal":
            refusal = None                      # already free: a no-op, not an error
        elif message["job_status"] != "PAUSED" or message["session_id"] is not None:
            refusal = UnblockRefused(
                409, "the turn is not stuck: only a paused turn with no "
                     "session can be unblocked", code="TURN_NOT_STUCK")
        else:
            cur.execute(
                "SELECT status FROM execution WHERE job_id = %s ORDER BY id DESC LIMIT 1",
                (message["job_id"],))
            execution = cur.fetchone()
            if execution is not None and execution["status"] == "running":
                refusal = UnblockRefused(
                    409, "the run has not been finalized yet; try again shortly", code="RUN_NOT_FINALIZED")

        changed = False
        if refusal is None and message is not None and message["job_state"] != "terminal":
            cur.execute("UPDATE message SET job_state = 'terminal' WHERE id = %s AND "
                        "job_state = 'published'", (message_id,))
            # The UPDATE, not the read, decides: two concurrent unblocks both pass the
            # guards, and only the one whose UPDATE matched a row may say it changed
            # anything or dispatch the event.
            changed = cur.rowcount == 1
    conn.commit()
    if refusal is not None:
        raise refusal
    if changed:
        _dispatch("conversation_unblock_after", ConversationUnblockedEvent(
            conversation_id=conversation_id, message_id=message_id, actor_id=actor_id))
    return changed


STOPPED = "Stopped"   # job.error_class of a turn the panel stopped


def open_turn(conn, conversation_id: int) -> dict | None:
    """The thread's top-level job that Stop acts on (`id`, `status`), or None.

    Found through the thread's executions, so a turn a channel started (Jira, a schedule)
    counts as well as a panel message's. Sub-agent jobs are not turns of the thread."""
    with conn.cursor() as cur:
        # ponytail: only the newest 50 runs of the thread are read; an open top-level turn
        # older than 50 later runs (its own sub-agents) would not get a Stop button.
        cur.execute(
            "SELECT j.id, j.status FROM (SELECT job_id, id FROM execution "
            "  WHERE conversation_id = %s ORDER BY id DESC LIMIT 50) x "
            "JOIN job j ON j.id = x.job_id "
            "WHERE j.depth = 0 AND j.status IN ('RUNNING', 'PAUSED') "
            "ORDER BY x.id DESC LIMIT 1", (conversation_id,))
        turn = cur.fetchone()
    conn.commit()
    return turn


def stop(conn, *, conversation_id: int) -> int:
    """End the thread's open turn so the thread is free again. Returns its job id.

    `pause_job` stops the run (SIGTERM, capabilities revoked, session kept). A `PAUSED` job
    with a session would hold the thread's line for ever (§4.4), so once the process is gone
    the job becomes `DEAD` and its message (a panel turn has one) terminal: the next turn
    resumes this turn's session (`threads.resolve_resume`). While the process is still
    alive the job stays `PAUSED` and the caller may stop again: freeing the line then would
    start the next turn beside it. The job comes from the thread, never from the caller.
    """
    from agento.framework.job_store import fetch_job, pause_job
    from agento.framework.runner import client as runner_client

    turn = open_turn(conn, conversation_id)
    if turn is None:
        raise SubmissionError(409, "no turn of this thread is running", code="NO_RUNNING_TURN")
    if turn["status"] == "RUNNING":
        try:
            pause_job(conn, turn["id"])
        except ValueError as exc:
            raise SubmissionError(409, str(exc), code="TURN_NOT_RUNNING") from exc
    job = fetch_job(conn, turn["id"])
    conn.commit()
    if runner_client.alive(job.runner_ref, f"job:{job.id}") != "dead":
        raise SubmissionError(409, "the run is still stopping; try again shortly", code="RUN_STILL_STOPPING")
    with conn.cursor() as cur:
        cur.execute("UPDATE job SET status = 'DEAD', error_message = %s, error_class = %s, "
                    "updated_at = NOW() WHERE id = %s AND status = 'PAUSED'",
                    ("Stopped from the panel", STOPPED, job.id))
        cur.execute("UPDATE message SET job_state = 'terminal' WHERE job_id = %s "
                    "AND job_state = 'published'", (job.id,))
    conn.commit()
    return job.id


def delete_conversation(conn, conversation_id: int) -> bool:
    """Delete a thread and everything under it (§10.1's operator path).

    The event is notification only and is dispatched after the commit: by then the row is
    gone, so there is nothing for an observer to read and nothing it can change. A channel
    may refuse the delete (`conversation_access(..., "delete")`); False is then returned.
    """
    from .retention import delete_tree

    # The SAME ordered delete the retention pass runs: an operator path that relied on the
    # DB cascade would drop `execution` rows nothing cascades to (they hang off `job`).
    if not delete_tree(conn, conversation_id):
        return False                # there was no thread; nothing was deleted to announce
    _dispatch("conversation_delete_after",
              ConversationDeletedEvent(conversation_id=conversation_id))
    return True


def lock_conversations(cur, conversation_ids, *, at: datetime | None = None) -> None:
    """Take the threads' row locks, in ascending id - the lock-order invariant (E9 §3.4) -
    and move their activity clock. One UPDATE does both: it locks the primary-key rows in
    index order, and every caller is about to write the threads' timeline.

    `at` is the time of an imported write (`conversation:backfill`): the clock moves to it
    only forward, so an old run does not mark its thread as active now."""
    ids = sorted(set(conversation_ids))
    if not ids:
        return
    marks = ",".join(["%s"] * len(ids))
    if at is None:
        cur.execute(f"UPDATE conversation SET last_activity_at = NOW() WHERE id IN ({marks})",
                    ids)
    else:
        cur.execute("UPDATE conversation SET last_activity_at = "
                    "GREATEST(COALESCE(last_activity_at, %s), %s) "
                    f"WHERE id IN ({marks})", [at, at, *ids])


def append_event(cur, conversation_id: int, *, kind: str, payload: dict, source_kind: str,
                 source_id: int, execution_id: str | None = None,
                 locked: bool = False, created_at: datetime | None = None) -> int | None:
    """The ONE writer of `conversation_event`. Returns the new id, or None for a repeat.

    The cursor is a global AUTO_INCREMENT, so two writers of one thread could take ids 10
    and 11 and commit 11 first - and a reader polling `id > cursor` would then move past 10
    for ever. The thread's row lock, taken before the insert and held to the commit, makes
    ids of one thread commit in the order they were allocated. A caller that writes several
    threads locks them all first with `lock_conversations` and passes `locked=True`.

    INSERT IGNORE: `uq_source` is the idempotency, and a re-delivery costs nothing.
    `created_at` is the original time of an imported event; None is now.
    """
    if not locked:
        lock_conversations(cur, [conversation_id], at=created_at)
    cur.execute(
        "INSERT IGNORE INTO conversation_event "
        "(conversation_id, execution_id, kind, payload, source_kind, source_id, created_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, CURRENT_TIMESTAMP(6)))",
        (conversation_id, execution_id, kind, json.dumps(payload), source_kind, source_id,
         created_at),
    )
    return cur.lastrowid if cur.rowcount == 1 else None


# --- channel threads (E9 §3.5) ------------------------------------------------

def ensure_channel_conversation(cur, *, thread_id: int, agent_view_id: int | None,
                                channel: str, external_ref: str | None, user_id: int | None,
                                title: str, at: datetime | None = None) -> int:
    """The channel conversation of a thread: created, or reactivated when it exists. An
    existing one keeps its owner, title and reference (F16). Returns its id."""
    cur.execute(
        "INSERT INTO conversation (user_id, agent_view_id, thread_id, title, channel, "
        "                          external_ref, last_activity_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, NOW())) "
        "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id), status = 'active'",
        (user_id, agent_view_id, thread_id, title[:MAX_TITLE], channel, external_ref, at))
    return cur.lastrowid


def retitle(cur, thread_id: int, title: str) -> None:
    """Rename the thread's conversation, in the caller's transaction."""
    cur.execute("UPDATE conversation SET title = %s WHERE thread_id = %s",
                (title[:MAX_TITLE], thread_id))


def set_channel_owner(cur, thread_id: int, user_id: int | None) -> None:
    """Give the thread's channel conversation a new owner, in the caller's transaction. The
    pin was the old owner's, so it goes. A panel conversation never changes owner."""
    cur.execute("UPDATE conversation SET user_id = %s, pinned_at = NULL "
                "WHERE thread_id = %s AND channel <> %s", (user_id, thread_id, PANEL_CHANNEL))


def link_execution(cur, *, execution_row_id: int, execution_id: str, job_id: int,
                   attempt: int, at: datetime | None = None) -> int | None:
    """Give a freshly minted run its conversation, and announce it there. Returns it.

    A conversation is 1:1 with a thread (framework/threads.py), so every job takes one
    path: the conversation of its thread. A panel thread has its conversation from
    `create_conversation`; any other thread gets an ownerless **channel conversation** here,
    created or reactivated, so every turn on one Jira issue, mail conversation or PR - and
    a sub-agent placed in its parent's thread, in any view - lands in one conversation. The
    conversation's view is the thread's, not the job's: a child in another view is shown to
    the readers of its parent's conversation. `at` is the start of an imported run.
    """
    cur.execute(
        "SELECT j.type, j.source, j.reference_id, j.max_attempts, j.thread_id, "
        "       j.parent_job_id, j.depth, j.resume_job_id, t.agent_view_id AS thread_view, "
        "       j.created_at, t.ref AS thread_ref, v.code AS agent_view "
        "FROM job j LEFT JOIN thread t ON t.id = j.thread_id "
        "LEFT JOIN agent_view v ON v.id = j.agent_view_id WHERE j.id = %s", (job_id,))
    job = cur.fetchone()
    if job is None or job["thread_ref"] is None:
        return None             # the claim gives every job a thread (`place_claim`)
    # A job that answers a user's message runs in that message's conversation, also when
    # the claim moved it out of the conversation's thread (an Outlook reply whose thread
    # read was turned off): the user waits for the answer where they posted. A claim that
    # mints before `complete_pending` wrote `message.job_id` (a window of one commit) and
    # a child of a detached reply take the thread path below.
    cur.execute("SELECT conversation_id FROM message WHERE job_id = %s LIMIT 1", (job_id,))
    asked = cur.fetchone()
    if asked is not None:
        conversation_id = asked["conversation_id"]
    elif job["thread_ref"].startswith(f"{SOURCE}:"):
        # A panel thread belongs to its user's conversation and never gets an ownerless
        # one: a run left after that conversation was deleted is shown nowhere.
        cur.execute("SELECT id FROM conversation WHERE thread_id = %s", (job["thread_id"],))
        row = cur.fetchone()
        if row is None:
            return None
        conversation_id = row["id"]
    else:
        ref = job["reference_id"]
        # The channel may name the owner and title of its conversation (a schedule's); a
        # conversation that exists keeps both.
        owner_id, title = _conversation_owner(cur, job["source"], ref) or (None, None)
        conversation_id = ensure_channel_conversation(
            cur, thread_id=job["thread_id"], agent_view_id=job["thread_view"],
            channel=job["source"], external_ref=ref, user_id=owner_id,
            title=title or f"{job['source']} {ref or f'job {job_id}'}", at=at)
        if job["depth"] == 0 and ref:
            # A panel reply continues the item of the channel's latest run
            # (`complete_pending`): in a mail conversation that is usually the newest mail,
            # not the first. A run of another source in the thread does not move it.
            cur.execute("UPDATE conversation SET external_ref = %s WHERE id = %s "
                        "AND channel = %s",
                        (ref, conversation_id, job["source"]))
    cur.execute("UPDATE execution SET conversation_id = %s WHERE id = %s",
                (conversation_id, execution_row_id))
    append_event(cur, conversation_id, kind="run.started", execution_id=execution_id,
                 source_kind="execution", source_id=execution_row_id, created_at=at,
                 payload={"job_id": job_id, "attempt": attempt,
                          "max_attempts": job["max_attempts"], "type": job["type"],
                          "source": job["source"], "reference_id": job["reference_id"],
                          # The panel nests a sub-agent's run under its parent's turn.
                          "parent_job_id": job["parent_job_id"], "depth": job["depth"],
                          "resume_job_id": job["resume_job_id"],
                          "agent_view": job["agent_view"],
                          # When the channel asked: the same on every attempt.
                          "queued_at": iso(job["created_at"])})
    return conversation_id


def _utf8(value: str, what: str) -> bytes:
    """The text as the bytes everything downstream stores and sends.

    JSON can carry a lone surrogate (`"\\ud800"`); UTF-8 cannot encode one. Refused here it
    is a 400 the caller can act on; carried past this gate, the first encode - the column,
    the SSE frame, a log line - raises `UnicodeEncodeError` and the caller gets a 500 for
    an input that was theirs to fix. Every text input this module accepts goes through it.
    """
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise SubmissionError(400, f"{what} must be valid UTF-8", code="INVALID_REQUEST") from None


def check_client_message_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_CLIENT_MESSAGE_ID:
        raise SubmissionError(
            400, f"client_message_id must be 1..{MAX_CLIENT_MESSAGE_ID} characters", code="INVALID_REQUEST")
    _utf8(value, "client_message_id")
    return value


def check_content(conn, value: object, *, allow_empty: bool = False) -> str:
    """`allow_empty` is a submission that carries files: the files ARE the message, and the
    run's prompt then names them alone (`Workflow.execute`)."""
    if not isinstance(value, str) or (not value and not allow_empty):
        raise SubmissionError(400, "content must be a non-empty string", code="INVALID_REQUEST")
    # Bytes, not characters: the column and every relay downstream count bytes.
    if len(_utf8(value, "content")) > config(conn, "limits/max_message_bytes"):
        raise SubmissionError(413, "message too large", code="MESSAGE_TOO_LARGE")
    return value


def check_upload_ids(conn, value: object) -> list[str] | None:
    """The staged ids a submission claims. None when the caller attached nothing."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SubmissionError(400, "upload_ids must be a list of strings", code="INVALID_REQUEST")
    if not value:
        return None
    if len(value) > config(conn, "limits/uploads_per_message"):
        raise SubmissionError(400, "too many files for one message", code="TOO_MANY_FILES")
    if len(set(value)) != len(value):
        raise SubmissionError(400, "upload_ids must be unique", code="INVALID_REQUEST")
    return value


UPLOAD_LOCK_WAIT_SECONDS = 10


def upload_owner(conversation_id: int) -> str:
    """The staging owner of a conversation (`framework/uploads.py`)."""
    return f"t{int(conversation_id)}"


@contextlib.contextmanager
def uploads_lock(conn, conversation_id: int):
    """Hold the conversation's upload lock: a claim and the sweep never interleave.

    The same `GET_LOCK` shape as the versioned-artifacts retention lock
    (`framework/access/launches.py`). A named lock belongs to its CONNECTION and survives
    COMMIT, so this must never run on a `db.pooled` one (`framework/db.py`).
    """
    name = f"cv_up:{int(conversation_id)}"
    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, %s) AS got", (name, UPLOAD_LOCK_WAIT_SECONDS))
        row = cur.fetchone()
    if not row or row["got"] != 1:
        raise uploads.UploadError(503, "uploads are busy, try again", code="UPLOAD_BUSY")
    try:
        yield
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT RELEASE_LOCK(%s)", (name,))


def check_title(value: object) -> str | None:
    """A thread may have no title; a title it has must be storable."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_TITLE:
        raise SubmissionError(400, f"title must be a string of at most {MAX_TITLE} characters",
                              code="TITLE_INVALID", params={"max": MAX_TITLE})
    _utf8(value, "title")
    return value


def check_panel_thread(row: dict) -> None:
    """Files are a PANEL composer feature (B-6). A channel turn is published with no
    attachment descriptor, so a file accepted here would reach the agent as a path to
    something that was never delivered. Both write routes ask this (CLS-1)."""
    if (row.get("channel") or PANEL_CHANNEL) != PANEL_CHANNEL:
        raise SubmissionError(400, "this conversation takes no files", code="FILES_NOT_ACCEPTED")


def submit_message(conn, *, conversation_id: int, user_id: int, client_message_id: str,
                   content: str, reactivate_actor_id: int | None = None,
                   writer: User | None = None, seen: dict | None = None,
                   upload_ids: list[str] | None = None, uploads_json: str | None = None
                   ) -> tuple[int, int, bool]:
    """(message_id, job_id, created). §4.1's three steps, of which this is 1 and 3.

    `user_id` is the poster: the message stores it, and it is the requester of the job.

    `reactivate_actor_id` makes the post into an archived thread (§3.2) part of THIS
    transaction: the revival and the pending message commit together, so the retention
    pass cannot archive the thread in between and leave the new turn in an archived one.

    `writer` and `seen` (the conversation row the route checked): a route's post. The read
    and write gates are asked again in this transaction, before the insert (SEC-7).

    `upload_ids` CLAIMS staged uploads for this message: a pure DB write of the descriptor
    into `message.uploads`, inside this transaction, under the conversation's upload lock -
    so the sweep cannot take a file between the descriptor and the commit. Nothing is ever
    moved; delivery copies. `uploads_json` is a descriptor that already exists (a
    regeneration reuses the one its original claimed) and is written verbatim.
    """
    # Around the lock too: `GET_LOCK` refusing is a 503 for the caller, not a 500.
    try:
        with (uploads_lock(conn, conversation_id) if upload_ids
              else contextlib.nullcontext()):
            return _submit_locked(conn, conversation_id=conversation_id, user_id=user_id,
                                  client_message_id=client_message_id, content=content,
                                  reactivate_actor_id=reactivate_actor_id, writer=writer,
                                  seen=seen, upload_ids=upload_ids, uploads_json=uploads_json)
    except uploads.UploadError as exc:
        raise SubmissionError(exc.status, str(exc), code=exc.code, params=exc.params) from None


def _submit_locked(conn, *, conversation_id: int, user_id: int, client_message_id: str,
                   content: str, reactivate_actor_id: int | None, writer: User | None,
                   seen: dict | None, upload_ids: list[str] | None,
                   uploads_json: str | None) -> tuple[int, int, bool]:
    created = True
    revived = False
    try:
        with conn.cursor() as cur:
            if writer is not None:
                if seen is None or seen["id"] != conversation_id:
                    raise ValueError("seen must be the conversation the route checked")
                _recheck_writer(conn, cur, writer, seen)
            # The thread's row lock BEFORE the message insert (E9 §3.4). The insert's FK
            # check takes a shared lock on the same row, so two posts that each hold one
            # and then ask `append_event` for the exclusive lock would deadlock.
            if reactivate_actor_id is not None:
                revived = _reactivate_locked(cur, conversation_id)
            else:
                lock_conversations(cur, [conversation_id])
            cur.execute(
                "INSERT INTO message (conversation_id, role, author_user_id, content, "
                "                     client_message_id, job_state) "
                "VALUES (%s, 'user', %s, %s, %s, 'pending')",
                (conversation_id, user_id, content, client_message_id),
            )
            message_id = cur.lastrowid
            if upload_ids:
                uploads_json = json.dumps(uploads.descriptor(
                    upload_owner(conversation_id), user_id, upload_ids, f"m{message_id}"))
            if uploads_json:
                cur.execute("UPDATE message SET uploads = %s WHERE id = %s",
                            (uploads_json, message_id))
            # An untitled thread is named by its first message (E9 chat UX, U9); a thread
            # created with a title keeps it. Under the row lock taken above.
            # A message that is only files is titled by its first file: an empty title would
            # leave the thread unnamed for ever, since the column is only set while NULL.
            first = json.loads(uploads_json)["files"][0]["as"] if uploads_json else None
            cur.execute("UPDATE conversation SET title = %s WHERE id = %s AND title IS NULL",
                        (derive_title(content or first or ""), conversation_id))
            # Only the winner announces the turn: the re-read path below is a replay of a
            # turn the thread has already announced, and the event row has no uniqueness
            # of its own that would save it from a second announcement.
            append_event(cur, conversation_id, kind="message.created",
                         payload={"message_id": message_id, "role": "user"},
                         source_kind="message", source_id=message_id,
                         locked=reactivate_actor_id is None)
        conn.commit()
    except uploads.UploadError as exc:
        conn.rollback()                 # the message is not written without its files
        raise SubmissionError(exc.status, str(exc), code=exc.code, params=exc.params) from None
    except SubmissionError:
        conn.rollback()                 # release the locks; nothing was written
        raise
    except pymysql.err.IntegrityError:
        conn.rollback()                 # the revival rolls back with it
        created = False
        revived = False
        if reactivate_actor_id is not None:
            # A replay of a turn this thread already holds. The thread still has to end up
            # active, and `reactivate` commits and announces on its own.
            reactivate(conn, conversation_id, actor_id=reactivate_actor_id)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM message WHERE conversation_id = %s AND client_message_id = %s",
                (conversation_id, client_message_id),
            )
            row = cur.fetchone()
        if row is None:
            raise
        message_id = row["id"]

    if revived:
        _dispatch("conversation_reactivate_after", ConversationReactivatedEvent(
            conversation_id=conversation_id, actor_id=reactivate_actor_id))
    # The event belongs to `complete_pending`: it is the call that publishes, and it is
    # reached from the sweep too. Announced from here it also fired for a REPLAY, which
    # accepts nothing and publishes nothing - an event for a transition that did not happen.
    job_id = complete_pending(conn, message_id)
    return message_id, job_id, created


TITLE_CHARS = 60


def regenerate(conn, *, conversation_id: int, message_id: int, user_id: int,
               client_message_id: str, writer: User | None = None, seen: dict | None = None
               ) -> tuple[int, int, bool]:
    """Ask the same question again, as a NEW turn. Same return as `submit_message`.

    The caller names the user message to re-ask: "the newest one" stops being a stable
    identity the moment a regeneration lands beside it. Retry identity is the caller's
    `client_message_id` against `uq_conversation_client_message`, so a repeated click
    replays into the same turn and a second, deliberate regeneration is a second id.

    Ordering needs nothing here: `ConversationOrderingObserver` already defers a turn of a
    thread whose earlier turn is unfinished (E3-E5 §4.4), at claim time, where the queue
    can hold it.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content, uploads FROM message WHERE id = %s AND conversation_id = %s "
            "AND role = 'user'",
            (message_id, conversation_id),
        )
        row = cur.fetchone()
    conn.commit()                        # the SELECT opened a transaction
    if row is None:
        raise SubmissionError(404, "message not found", code="MESSAGE_NOT_FOUND")
    return submit_message(conn, conversation_id=conversation_id, user_id=user_id,
                          client_message_id=client_message_id, content=row["content"],
                          reactivate_actor_id=user_id, writer=writer, seen=seen,
                          # Verbatim, `key` included: the new turn reuses the files the
                          # original already had DELIVERED to the thread. Staging is long
                          # gone by then, and nothing has to be re-uploaded.
                          uploads_json=uploads.descriptor_json(row["uploads"]))


def derive_title(content: str) -> str:
    """The first message, whitespace collapsed, cut on a word boundary to TITLE_CHARS."""
    text = " ".join(content.split())
    if len(text) <= TITLE_CHARS:
        return text
    cut = text[:TITLE_CHARS - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


def complete_pending(conn, message_id: int) -> int:
    """Publish the job for a `pending` message and record it. Idempotent (§4.1 steps 2-3).

    The idempotency key is derived from the message id, so a crash between the publish and
    the update re-publishes into the same job instead of a second one.

    The requester is the message's poster and nobody else (F19). A NULL author - deleted
    before publication, a legacy channel message, no row - publishes with no requester, never
    as the conversation's owner (SEC-7, SEC-9).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT m.id, m.content, m.uploads, m.job_id, m.job_state, m.conversation_id, "
            "       m.author_user_id, c.agent_view_id, c.channel, c.external_ref, c.thread_id "
            "FROM message m JOIN conversation c ON c.id = m.conversation_id "
            "WHERE m.id = %s",
            (message_id,),
        )
        row = cur.fetchone()
    conn.commit()  # the SELECT opened a transaction
    if row is None:
        raise SubmissionError(404, "message not found", code="MESSAGE_NOT_FOUND")
    if row["job_state"] != "pending":
        return row["job_id"]              # already published: nothing happened here

    attachments = uploads.descriptor_json(row.get("uploads"))
    # The user's text only: `Workflow.execute` names the files of `attachments` in the run.
    prompt = row["content"]
    requester = (None if row["author_user_id"] is None else
                 JobRequester(key=f"user:{row['author_user_id']}", trust=RequesterTrust.ACCOUNT))
    if row["channel"] == PANEL_CHANNEL:
        job_id = publish_job(
            source=SOURCE,
            agent_type=resolve_job_type(JOB_TYPE),
            agent_view_id=row["agent_view_id"],
            reference_id=f"{row['conversation_id']}:{row['id']}",
            idempotency_key=f"conversation:{row['conversation_id']}:{row['id']}",
            requester=requester,
            priority=50,
            prompt=prompt,
            attachments=attachments,
            # Every turn of one conversation is one thread: a turn continues the last one.
            thread=panel_thread_ref(row["conversation_id"]),
        )
    else:
        # A channel thread mirrors an external system, so the turn continues THAT task:
        # a `followup` job on the thread's own source and reference. The branch lives here,
        # in the one publisher the route and `sweep_pending` both call (EVT-2) - a second
        # publish path beside it would let the sweep re-publish the wrong contract.
        job_id = publish_job(
            source=row["channel"],
            agent_type=resolve_job_type(FOLLOWUP_JOB_TYPE),
            agent_view_id=row["agent_view_id"],
            reference_id=row["external_ref"],
            idempotency_key=f"channel-reply:{row['conversation_id']}:{row['id']}",
            requester=requester,
            priority=50,
            context=prompt,
            # No `attachments`: the panel composer is the only one that attaches files, and
            # a file in a channel reply belongs in the external system it goes to.
            # The channel's own thread: the reply is the next turn of the mail conversation,
            # issue or PR, and its run lands in this conversation (`link_execution`). A
            # thread whose view is gone has no owner to join (`join_thread`): the reply then
            # gets its default thread.
            thread_id=row["thread_id"] if row["agent_view_id"] is not None else None,
        )
    with conn.cursor() as cur:
        # The JOB row first, then the message: the finalizer takes them in that order, and
        # two transactions that take the same two rows in opposite orders deadlock (SCL-1).
        # Reading the status under that lock is also what makes the state below correct:
        # the job may have finished between the publish above and this attachment, and
        # then nobody would move the turn off `published` until `reconcile_terminal`.
        cur.execute("SELECT status FROM job WHERE id = %s FOR UPDATE", (job_id,))
        status = (cur.fetchone() or {}).get("status")
        # Same statuses as `reconcile_terminal`: TODO/RUNNING/PAUSED is a live or retried job.
        state = "terminal" if status in TERMINAL_STATUSES else "published"
        cur.execute(
            "UPDATE message SET job_id = %s, job_state = %s "
            "WHERE id = %s AND job_state = 'pending'",
            (job_id, state, message_id),
        )
        # Two callers can both read `pending` - the route and the sweep, or two sweeps. The
        # conditional UPDATE is what decides which one made the transition; ignoring its
        # rowcount announced the same turn twice (EVT-4). The loser answers with the job id
        # that was stored, which the idempotency key makes the same job anyway.
        published_here = cur.rowcount == 1
        if not published_here:
            cur.execute("SELECT job_id FROM message WHERE id = %s", (message_id,))
            job_id = (cur.fetchone() or {}).get("job_id") or job_id
    conn.commit()
    if published_here:
        _dispatch("conversation_message_after", ConversationMessageEvent(
            conversation_id=row["conversation_id"], message_id=message_id, job_id=job_id))
    return job_id


def sweep_pending(conn, *, grace_seconds: int, limit: int = 500) -> int:
    """Finish every `pending` message older than the grace period. Returns how many."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM message WHERE job_state = 'pending' "
            # <=, so a zero grace period means "every pending row", not "none of the ones
            # written this second".
            "AND created_at <= NOW(6) - INTERVAL %s SECOND ORDER BY id LIMIT %s",
            (grace_seconds, limit),
        )
        ids = [r["id"] for r in cur.fetchall()]
    conn.commit()
    for message_id in ids:
        complete_pending(conn, message_id)
    return len(ids)


def sweep_uploads(conn, *, retention_hours: int) -> int:
    """Remove staged files that no live message needs any more. Returns how many.

    Staging is the record of what was uploaded and not yet claimed, so the sweep is the
    only thing that empties it. It holds the conversation's upload lock, which a claim
    also holds from before it reads the directory until after it commits - so a file can
    never be taken between the descriptor and the message that names it.

    A claimed file stays until the THREAD holds its delivered copy: delivery copies from
    staging at run preparation, and a retry prepares again. Job state is deliberately not
    the signal - a run can reach a terminal state by failing during preparation, before the
    copy, and a retry would then find the only copy gone (BUG). Once the copy is there, it
    is what every later turn reuses (`regenerate`), so the source goes at the next tick.
    """
    taken = 0
    for conversation_id in uploads.owners("t"):
        try:
            taken += _sweep_one(conn, conversation_id, retention_hours)
        except uploads.UploadError:
            continue          # busy: this conversation waits for the next tick
    return taken


def _sweep_one(conn, conversation_id: int, retention_hours: int) -> int:
    """One conversation's staging, under its own lock."""
    taken = 0
    owner = upload_owner(conversation_id)
    with uploads_lock(conn, conversation_id):
        with conn.cursor() as cur:
            cur.execute(
                # The thread is the CONVERSATION's (007_thread.sql); a message has none.
                "SELECT m.uploads, t.`key` AS thread_key FROM message m "
                "JOIN conversation c ON c.id = m.conversation_id "
                "LEFT JOIN thread t ON t.id = c.thread_id "
                "WHERE m.conversation_id = %s AND m.uploads IS NOT NULL",
                (conversation_id,))
            rows = cur.fetchall()
        conn.commit()                     # the SELECT opened a transaction
        # EVERY message that still names a source, whatever its job reached: what releases
        # the source is the thread holding the delivered copy, never the job's state.
        live = {Path(f["from"]).parent.name
                for row in rows
                if not attachments_delivered(row["thread_key"], uploads.descriptor_json(row["uploads"]))
                for f in json.loads(uploads.descriptor_json(row["uploads"]))["files"]}
        for user_id in uploads.users(owner):
            for upload_id in uploads.expired_dirs(owner, user_id, retention_hours):
                if upload_id in live:
                    continue
                uploads.remove(owner, user_id, upload_id)
                taken += 1
    return taken


def reconcile_terminal(conn, limit: int = 500) -> int:
    """Advance `published` messages whose job already finished (PRD:172).

    Normally §5.3's finalizer does this. A crash between the job's terminal commit and that
    write would strand a message at `published` for ever, and §4.4 reads exactly this column
    to decide whether the next turn may run - so the thread would be blocked with no way out.

    `TODO`, `RUNNING` and `PAUSED` are left alone on purpose: a retry and a stale recovery
    both pass back through `TODO` with the execution finished, and advancing there would let
    the next turn run beside the retry. `PAUSED` is §4.5's case and has its own route.
    """
    with conn.cursor() as cur:
        # Selected first, then updated by id: MySQL refuses LIMIT on a multi-table UPDATE.
        cur.execute(
            "SELECT m.id FROM message m JOIN job j ON j.id = m.job_id "
            "WHERE m.job_state = 'published' AND j.status IN %s "
            "ORDER BY m.id LIMIT %s",
            (TERMINAL_STATUSES, limit),
        )
        ids = [r["id"] for r in cur.fetchall()]
        if not ids:
            conn.commit()
            return 0
        placeholders = ",".join(["%s"] * len(ids))
        cur.execute(
            f"UPDATE message SET job_state = 'terminal' "
            f"WHERE job_state = 'published' AND id IN ({placeholders})",
            tuple(ids),
        )
        advanced = cur.rowcount
    conn.commit()
    return advanced
