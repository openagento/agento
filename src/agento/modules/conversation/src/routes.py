"""The conversation REST surface (PRD E3-E5 §4.1, §9).

Every handler resolves the thread through `service.load_visible`, so a caller who cannot
reach it gets 404 - never 403, which would confirm that the thread exists.

The paths live under `/api/conversation/`, the prefix the module owns. The PRD writes
`/api/conversations`; the §11 rule gives a module `/api/<its own name>/` and nothing else,
and the rule wins over the spelling.
"""
from __future__ import annotations

import re
from datetime import datetime

from agento.framework import uploads
from agento.web.api import Request, Response, error

from . import retention, service

_iso = service.iso


def _conversation_json(row: dict, me: int) -> dict:
    """`owned`: the caller's own thread. A linked reader (a requester the thread's jobs link to the
    caller) gets `owned` false and never the owner's pin."""
    owned = row["user_id"] == me
    return {"id": row["id"], "agent_view_id": row["agent_view_id"], "title": row["title"],
            "status": row["status"], "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]), "channel": row["channel"],
            "external_ref": row["external_ref"],
            "last_activity_at": _iso(row["last_activity_at"]), "live": bool(row.get("live")),
            "owned": owned, "pinned": owned and row["pinned_at"] is not None}


def _run_json(row: dict, details: bool, *, admin: bool) -> dict:
    """Without run details a run keeps its shape; harness, provider, credential, model, tokens
    and the job link are omitted. The tool risk assessment is an admin's only, never a
    `conversation.run_details` grant's (PRD tool labels §4)."""
    if not details:
        return {"execution_id": row["execution_id"], "attempt": row["attempt"],
                "status": row["status"], "started_at": _iso(row["started_at"]),
                "finished_at": _iso(row["finished_at"]), "requester": row["requester"]}
    body = {"execution_id": row["execution_id"], "job_id": row["job_id"],
            "attempt": row["attempt"], "status": row["status"],
            "started_at": _iso(row["started_at"]), "finished_at": _iso(row["finished_at"]),
            "type": row["type"], "harness": row["harness"], "provider": row["provider"],
            "credential": row["credential"], "model": row["model"],
            "input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"],
            "parent_job_id": row["parent_job_id"], "depth": row["depth"],
            "resume_job_id": row["resume_job_id"], "agent_view": row["agent_view"],
            "requester": row["requester"]}
    if admin:
        body["tool_risk"] = service.tool_risk(row.get("tool_risk"))
    return body


def _message_json(row: dict) -> dict:
    reason = row.get("blocked_reason")
    return {"id": row["id"], "role": row["role"], "content": row["content"],
            "attachments": service.attachment_names(row.get("uploads")),
            "client_message_id": row["client_message_id"], "job_id": row["job_id"], "author": row["author"],
            "job_state": row["job_state"], "created_at": _iso(row["created_at"]),
            # A reader must be able to tell "waiting" from "stuck" (§4.5).
            "blocked": reason is not None, "blocked_reason": reason,
            "stopped": row.get("error_class") == service.STOPPED}


def _visible(req: Request) -> dict | None:
    return service.load_visible(req.conn, conversation_id=int(req.params["id"]),
                                user=req.session.user)


def by_job(req: Request) -> Response:
    """The conversation of a job's thread, as `{id}`, for the job detail's link to it."""
    with req.conn.cursor() as cur:
        cur.execute("SELECT c.id FROM job j JOIN conversation c ON c.thread_id = j.thread_id WHERE j.id = %s",
                    (int(req.params["id"]),))
        row = cur.fetchone()
    if row is None or service.load_visible(req.conn, conversation_id=row["id"], user=req.session.user) is None:
        return error(404, "not found", code="NOT_FOUND")
    return Response(200, {"id": row["id"]})


def create(req: Request) -> Response:
    body = req.json if isinstance(req.json, dict) else {}
    view_id = body.get("agent_view_id")
    if not (isinstance(view_id, int) and not isinstance(view_id, bool) and view_id > 0):
        return error(400, "agent_view_id must be a positive integer", code="INVALID_REQUEST")
    try:
        title = service.check_title(body.get("title"))
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)

    user = req.session.user
    # The gate the reads use, applied before the row exists: a thread may not be created
    # against a scope its owner could not then read.
    with req.conn.cursor() as cur:
        cur.execute("SELECT workspace_id FROM agent_view WHERE id = %s", (view_id,))
        row = cur.fetchone()
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    from agento.framework.access.accounts import can_reach, scope_is_active
    if not can_reach(req.conn, user, workspace_id=row["workspace_id"], agent_view_id=view_id) \
            or not scope_is_active(req.conn, view_id):
        return error(404, "not found", code="NOT_FOUND")

    conversation_id = service.create_conversation(
        req.conn, user_id=user.id, agent_view_id=view_id, title=title)
    return Response(201, {"id": conversation_id})


def index(req: Request) -> Response:
    """`?scope=mine` (default), `?scope=channels[&channel=<source>]` - admins only, or
    `?scope=shared[&before=<thread id>]` - `{conversations, next}`, keyset by thread id."""
    scope = req.query.get("scope", "mine")
    if scope not in ("mine", "channels", "shared"):
        return error(400, "scope must be mine, channels or shared", code="INVALID_REQUEST")
    limit = service.config(req.conn, "history/page_size")
    if scope == "shared":
        cursor = req.query.get("before")
        if cursor is not None and not re.fullmatch(r"[0-9]{1,19}", cursor):
            return error(400, "before must be a cursor from a shared page", code="INVALID_REQUEST")
        rows, next_cursor = service.list_shared(
            req.conn, user=req.session.user, limit=limit,
            before=int(cursor) if cursor is not None else None)
        return Response(200, {"conversations": [_conversation_json(r, req.session.user.id) for r in rows],
                              "next": next_cursor})
    before = None
    if req.query.get("before"):
        if scope != "channels" or not re.fullmatch(r"[0-9]{1,12}:[0-9]{1,19}", req.query["before"]):
            return error(400, "before must be a cursor from a channels page", code="INVALID_REQUEST")
        ts, _, rid = req.query["before"].partition(":")
        before = (int(ts), int(rid))
    rows = service.list_visible(req.conn, user=req.session.user, limit=limit,
                                channels=scope == "channels",
                                channel=req.query.get("channel") or None, before=before)
    body = [_conversation_json(r, req.session.user.id) for r in rows]
    if scope == "channels":
        for item, row in zip(body, rows, strict=True):
            item["cursor"] = service.channel_cursor(row)
    return Response(200, body)


def show(req: Request) -> Response:
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    body = _conversation_json(
        dict(row, live=service.is_live(req.conn, conversation_id=row["id"])), req.session.user.id)
    details = service.can_see_run_details(req.conn, req.session.user, row)
    body["run_details"] = details
    # The panel shows its channel composer only for a reader who may post (the route
    # checks the same grant anyway; this keeps a control the reader cannot use off screen).
    if row["channel"] != service.PANEL_CHANNEL:
        body["channel_write"] = service.can_write_channel(req.conn, req.session.user, row)
    # Stop shows while the thread has an open top-level turn; the route checks the write gate.
    body["stoppable"] = service.open_turn(req.conn, row["id"]) is not None
    admin = req.session is not None and req.session.user.role == "admin"
    body["runs"] = [_run_json(r, details, admin=admin)
                    for r in service.list_runs(req.conn, conversation_id=row["id"])]
    # Ids, nesting and status only: what the timeline already shows every reader.
    body["jobs"] = (service.list_subagent_jobs(req.conn, thread_id=row["thread_id"])
                    if row["thread_id"] is not None else [])
    return Response(200, body)


def update(req: Request) -> Response:
    """Rename (`title`) and pin (`pinned`) - the two things a user may change on a thread.

    Both are the owner's own view of the thread. On a channel thread only its owner has
    one (a schedule's conversation, D-32); a reader the channel shares it with does not.
    """
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    if not _may_manage(req, row, admin=False):
        return error(403, "forbidden", code="FORBIDDEN")
    body = req.json if isinstance(req.json, dict) else {}
    if "title" not in body and "pinned" not in body:
        return error(400, "title or pinned is required", code="INVALID_REQUEST")
    if "pinned" in body and not isinstance(body["pinned"], bool):
        return error(400, "pinned must be a boolean", code="INVALID_REQUEST")
    # Everything is validated BEFORE the write, and the write is one transaction: a refused
    # field must not leave the other one saved.
    try:
        title = service.check_title(body["title"]) if "title" in body else service.KEEP
        service.update_thread(req.conn, row["id"], user_id=row["user_id"], title=title,
                              pinned=body.get("pinned"))
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(200, _conversation_json(
        dict(_visible(req) or row, live=service.is_live(req.conn, conversation_id=row["id"])),
        req.session.user.id))


def _may_manage(req: Request, row: dict, *, admin: bool) -> bool:
    """Rename, pin and archive: a panel thread to whoever reads it (its owner or an admin);
    a channel thread to its owner, and for archive an admin - never to a reader by share."""
    user = req.session.user
    return (row["channel"] == service.PANEL_CHANNEL or row["user_id"] == user.id
            or (admin and user.role == "admin"))


def destroy(req: Request) -> Response:
    """Archive, not delete: §10.1's deletion is an operator path with its own ordering."""
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    if not _may_manage(req, row, admin=True):
        return error(403, "forbidden", code="FORBIDDEN")
    assert req.session is not None  # auth='session'
    user = req.session.user
    owned = row["channel"] != service.PANEL_CHANNEL and user.role != "admin"
    try:
        service.archive(req.conn, row["id"], actor_id=user.id, reason="manual",
                        owner_id=row["user_id"] if owned else None)
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(200, {"id": row["id"], "status": "archived"})


def messages(req: Request) -> Response:
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    limit = service.config(req.conn, "history/page_size")
    rows = service.list_messages(req.conn, conversation_id=row["id"], limit=limit)
    return Response(200, [_message_json(r) for r in rows])


def events(req: Request) -> Response:
    """Replay the thread's events after a cursor (§6.4).

    The same `load_visible` gate as every other read, so a caller who lost reach replays
    nothing: a stream that outlived its grant would be a read the panel never re-checks.
    """
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    # `0` for an absent `after`, and it IS asked of the watermark - unlike the live stream,
    # where no cursor means "start at the newest" and can therefore lose nothing. Here no
    # cursor means "from the beginning", which is a claim on exactly the rows a prune took,
    # so the survivors would be a gap presented as complete history.
    after = req.query.get("after", "0")
    if not after.isdigit():
        return error(400, "after must be a non-negative integer", code="INVALID_REQUEST")
    if retention.cursor_expired(req.conn, conversation_id=row["id"], cursor=int(after)):
        # The rows this caller asked to continue from are gone. Answering the survivors
        # would be a gap presented as complete history (§10.1).
        return error(409, "cursor_expired", code="CURSOR_EXPIRED")
    rows = service.list_events(req.conn, conversation_id=row["id"], after_id=int(after),
                               limit=service.config(req.conn, "history/page_size"))
    return Response(200, service.project_events(req.conn, rows, req.session.user, row))


def timeline(req: Request) -> Response:
    """One page of the thread's timeline, newest first in paging, oldest first in the body.

    `before` and `before_at` are the id and time of the oldest event the client holds; without
    them the page is the newest. A `before` at or below the prune watermark is 409, like
    replay: the page under it is gone. A bare `before` (the form before time order) reads its
    event's time, and is 409 when that event is gone: its time is never guessed.
    """
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    before, limit = req.query.get("before"), req.query.get("limit")
    if (before is not None and not before.isdigit()) or (limit is not None and not limit.isdigit()):
        return error(400, "before and limit must be non-negative integers", code="INVALID_REQUEST")
    at = None
    if (before_at := req.query.get("before_at")) is not None:
        try:
            at = datetime.fromisoformat(before_at.removesuffix("Z"))
        except ValueError:
            at = None
        if before is None or at is None or at.tzinfo is not None:
            return error(400, "before_at must be a UTC ISO time, sent with before", code="INVALID_REQUEST")
    cursor = None
    if before is not None:
        if retention.cursor_expired(req.conn, conversation_id=row["id"], cursor=int(before),
                                    at=at):
            return error(409, "cursor_expired", code="CURSOR_EXPIRED")
        cursor = ((at, int(before)) if at is not None else
                  service.event_anchor(req.conn, conversation_id=row["id"], event_id=int(before)))
        if cursor is None:
            return error(409, "cursor_expired", code="CURSOR_EXPIRED")
    rows, has_older, newest_id = service.list_timeline(
        req.conn, conversation_id=row["id"], before=cursor,
        limit=int(limit) if limit else service.config(req.conn, "history/page_size"))
    return Response(200, {"events": service.project_events(req.conn, rows, req.session.user, row),
                          "has_older": has_older,
                          "newest_id": newest_id if cursor is None else
                          (rows[-1]["id"] if rows else None)})


def unblock(req: Request) -> Response:
    """Free a thread stuck on an unrecoverable paused turn (§4.5).

    Whoever can READ the thread may free it: it grants nothing new, it only lets the thread
    move again. The refusals are 409 - the caller can see the thread, so hiding the reason
    would leave them with a thread that is stuck for no stated cause.
    """
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    try:
        changed = service.unblock(req.conn, conversation_id=row["id"],
                                  message_id=int(req.params["message_id"]),
                                  actor_id=req.session.user.id)
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(200, {"message_id": int(req.params["message_id"]),
                          "job_state": "terminal", "changed": changed})


def stop(req: Request) -> Response:
    """Stop the thread's running turn. The next message continues its session (`service.stop`).

    A stop is a write, so it has the write gate of a post."""
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    refusal = _write_refusal(req, row)
    if refusal is not None:
        return refusal
    try:
        job_id = service.stop(req.conn, conversation_id=row["id"])
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(200, {"job_id": job_id, "status": "DEAD"})


def _write_refusal(req: Request, row: dict) -> Response | None:
    """`service.write_refusal`, for EVERY write route (CLS-1). The submission asks it again
    under the locks (SEC-7)."""
    refusal = service.write_refusal(req.conn, req.session.user, row)
    return None if refusal is None else error(refusal.status, str(refusal), code=refusal.code, params=refusal.params)


def upload(req: Request) -> Response:
    """Stage ONE file for the next message of this thread (PRD E3-E5 §4.1).

    Staging is per (conversation, user): the id this returns is only usable by the caller,
    in this thread, and only until it is claimed or swept. The write gates are the ones
    `send` asks - a caller who may not post may not stage either.
    """
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    refusal = _write_refusal(req, row)
    if refusal is not None:
        return refusal
    try:
        service.check_panel_thread(row)
        name, data = uploads.parse_one_file(req.body, req.headers.get("Content-Type") or "")
        uploads.check_bytes(req.conn, data)
        upload_id, stored = uploads.store(service.upload_owner(row["id"]), req.session.user.id, name, data)
    except uploads.UploadError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(201, {"upload_id": upload_id, "name": stored, "bytes": len(data)})


def regenerate(req: Request) -> Response:
    """Re-ask a user message as a new turn (§4.1's submission, with content from a row)."""
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    refusal = _write_refusal(req, row)
    if refusal is not None:
        return refusal
    body = req.json if isinstance(req.json, dict) else {}
    try:
        client_message_id = service.check_client_message_id(body.get("client_message_id"))
        message_id = body.get("message_id")
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id < 1:
            raise service.SubmissionError(400, "message_id must be a positive integer", code="INVALID_REQUEST")
        if body.get("upload_ids") is not None:
            # A regeneration reuses the source message's own files, key included. The two
            # are alternatives, not a merge: silently dropping the ids would send a message
            # the user believes carries the file they just picked (B-7).
            raise service.SubmissionError(400, "a regeneration takes no upload_ids", code="INVALID_REQUEST")
        new_id, job_id, created = service.regenerate(
            req.conn, conversation_id=row["id"], message_id=message_id,
            user_id=req.session.user.id, client_message_id=client_message_id,
            writer=req.session.user, seen=row)
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(201 if created else 200, {"message_id": new_id, "job_id": job_id})


def send(req: Request) -> Response:
    row = _visible(req)
    if row is None:
        return error(404, "not found", code="NOT_FOUND")
    refusal = _write_refusal(req, row)
    if refusal is not None:
        return refusal
    body = req.json if isinstance(req.json, dict) else {}
    try:
        client_message_id = service.check_client_message_id(body.get("client_message_id"))
        upload_ids = service.check_upload_ids(req.conn, body.get("upload_ids"))
        if upload_ids is not None:
            service.check_panel_thread(row)
        # A message that carries files needs no text of its own.
        content = service.check_content(req.conn, body.get("content"),
                                        allow_empty=upload_ids is not None)
        # A post into an archived thread REACTIVATES it (§3.2) - it is not refused. The
        # submission is validated first, so a rejected body does not revive a thread the
        # caller never managed to post into; the revival then happens INSIDE the insert's
        # own transaction, so retention cannot archive the thread between the two.
        message_id, job_id, created = service.submit_message(
            req.conn, conversation_id=row["id"], user_id=req.session.user.id,
            client_message_id=client_message_id, content=content,
            reactivate_actor_id=req.session.user.id, writer=req.session.user, seen=row,
            upload_ids=upload_ids)
    except service.SubmissionError as exc:
        return error(exc.status, str(exc), code=exc.code, params=exc.params)
    return Response(201 if created else 200,
                    {"message_id": message_id, "job_id": job_id})
