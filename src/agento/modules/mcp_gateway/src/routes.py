"""The connectors REST surface under ``/api/mcp_gateway/`` (plan §7).

Every route names the one leaf ``mcp_gateway`` in ``di.json``: whoever holds it may do all of it, secrets
included. Every refusal has a ``code``; the body never holds a header value.
"""
from __future__ import annotations

from agento.web import api, toolbox_client
from agento.web.api import Request, Response, refusal

from . import service


def _run(req: Request, fn) -> Response:
    assert req.session is not None  # every module route is auth='session'
    user = req.session.user
    try:
        return fn(user, toolbox_client.web_subject(user))
    except service.ConnectorError as exc:
        return refusal(exc)


def _with_sync(conn, connector_id: int, actor: str, action: str = "sync") -> Response:
    result = service.discover(conn, connector_id, action, actor=actor)
    return Response(200, {"connector": service.get_connector(conn, connector_id),
                          "result": {"ok": result.ok, "code": result.code, **result.body}})


def list_connectors(req: Request) -> Response:
    """GET /api/mcp_gateway/connectors"""
    return _run(req, lambda *_: Response(200, {"connectors": service.list_connectors(req.conn)}))


def create(req: Request) -> Response:
    """POST /api/mcp_gateway/connectors: create, then the first sync."""
    def go(user, actor):
        created = service.create_connector(req.conn, api._body(req), actor=actor)
        out = _with_sync(req.conn, created["id"], actor)
        return Response(201, out.body)

    return _run(req, go)


def get(req: Request) -> Response:
    """GET /api/mcp_gateway/connectors/<id>, with what a delete would remove."""
    def go(*_):
        cid = int(req.params["id"])
        return Response(200, {**service.get_connector(req.conn, cid), "impact": service.delete_impact(req.conn, cid)})

    return _run(req, go)


def update(req: Request) -> Response:
    """PATCH /api/mcp_gateway/connectors/<id>: name, URL, public headers, auth type. A config change syncs."""
    def go(user, actor):
        cid = int(req.params["id"])
        before = service.get_connector(req.conn, cid)
        after = service.update_connector(req.conn, cid, api._body(req), actor=actor)
        if after["url"] != before["url"] or after["auth_type"] != before["auth_type"] \
                or after["public_headers"] != before["public_headers"]:
            return _with_sync(req.conn, cid, actor)
        return Response(200, {"connector": after, "result": None})

    return _run(req, go)


def put_secrets(req: Request) -> Response:
    """PUT /api/mcp_gateway/connectors/<id>/secrets: write-only; replaces every secret header, then syncs."""
    def go(user, actor):
        cid = int(req.params["id"])
        service.set_secrets(req.conn, cid, api._body(req), actor=actor)
        return _with_sync(req.conn, cid, actor)

    return _run(req, go)


def delete(req: Request) -> Response:
    """DELETE /api/mcp_gateway/connectors/<id>"""
    def go(user, actor):
        service.delete_connector(req.conn, int(req.params["id"]), actor=actor)
        return Response(204)

    return _run(req, go)


def test(req: Request) -> Response:
    """POST /api/mcp_gateway/connectors/<id>/test: initialize and list, metadata only."""
    return _run(req, lambda user, actor: _with_sync(req.conn, int(req.params["id"]), actor, "test"))


def sync(req: Request) -> Response:
    """POST /api/mcp_gateway/connectors/<id>/sync: refresh the tools."""
    return _run(req, lambda user, actor: _with_sync(req.conn, int(req.params["id"]), actor))


def sync_by_identifier(req: Request) -> Response:
    """POST /api/mcp_gateway/connectors/by/<identifier>/sync: the same refresh, for the Tools screen's group row."""
    return _run(req, lambda user, actor: _with_sync(
        req.conn, service.connector_id_of(req.conn, req.params["identifier"]), actor))


def enable(req: Request) -> Response:
    """POST /api/mcp_gateway/connectors/<id>/enable"""
    return _run(req, lambda user, actor: Response(200, {
        "connector": service.set_enabled(req.conn, int(req.params["id"]), True, actor=actor), "result": None}))


def disable(req: Request) -> Response:
    """POST /api/mcp_gateway/connectors/<id>/disable"""
    return _run(req, lambda user, actor: Response(200, {
        "connector": service.set_enabled(req.conn, int(req.params["id"]), False, actor=actor), "result": None}))
