"""The panel API, the launch redeem, and the authorization endpoints the proxy calls.

The allow/deny decision behind /internal/authz/app is E2's; the path it decides on is parsed
once, in app_path (E6). Shares never reach web: the artifacts server checks them (E6).

`web` shares db-net with `toolbox` and `cron`, so reachability proves nothing: a request is from
the proxy only if it carries the secret the proxy and web alone can read. Nothing on this
listener may trust an identity or forwarding header without that check.

FastAPI under uvicorn (DECISIONS.md 2026-10-09). SEC-12 is one ASGI middleware (`Sec12`) in
front of the router; handlers stay `api.Request` -> `api.Response` in the thread pool (PyMySQL blocks).
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qsl

import anyio
import uvicorn
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.routing import BaseRoute, Match

from agento.framework import i18n
from agento.framework.access import accounts, acl, sessions

from . import api, rate_limit, security
from .streaming import StreamingResponse

AUTHZ_PATHS = ("/internal/authz/app",)
REDEEM_PATH = "/internal/launch/redeem"


def _from_proxy(given: str) -> bool:
    # Read per request: web may start before the proxy has written the file.
    try:
        secret = Path(os.environ.get("AGENTO_PROXY_SECRET_FILE", "/run/agento/proxy-secret")
                      ).read_text().strip()
    except OSError:
        return False
    return bool(secret) and hmac.compare_digest(given.encode(), secret.encode())


def _client_ip(headers, peer: str | None) -> str | None:
    """The address of the browser, as `proxy` saw it (SEC-12). Trusted only with the proxy secret,
    which is why a caller cannot name its own bucket. This proves the proxy, not an identity, so it
    is not `_proxy_trusted` and exempts nothing. Without the secret, or with a value that is no
    address, the socket peer stays."""
    given = headers.get("X-Agento-Client-Ip")
    if given and _from_proxy(headers.get("X-Agento-Proxy-Auth", "")):
        try:
            return str(ipaddress.ip_address(given.strip()))
        except ValueError:
            pass
    return peer


_WRITES = ("POST", "PUT", "PATCH", "DELETE")
MAX_JSON_BODY = 64 * 1024
_SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)
_REVALIDATED = ("Cache-Control", "private, max-age=0")
_NOT_MODIFIED = 304
_REVALIDATED_STATUSES = (200, _NOT_MODIFIED)
# Streams sleep in their generator between polls, so they get their own thread budget: on the
# request pool 40 idle streams would stop every other request.
# ponytail: one thread per open stream; an async poll loop in conversation/src/stream.py past it.
MAX_STREAMS = 256
_STREAMS = anyio.CapacityLimiter(MAX_STREAMS)


def connect():
    from agento.framework.database_config import DatabaseConfig
    from agento.framework.db import get_connection

    return get_connection(DatabaseConfig.from_env())


def _too_many(retry) -> api.Response:
    refused = api.error(429, "too many requests", code="RATE_LIMITED")
    refused.headers.append(("Retry-After", str(retry)))
    return refused


def _unavailable() -> api.Response:
    return api.error(503, "service unavailable", code="SERVICE_UNAVAILABLE")


def _not_the_proxy() -> api.Response:
    return api.Response(401, b"")


def _outside_the_api() -> api.Response:
    return api.Response(404, b"")


def _limiter_unavailable(exc: Exception) -> api.Response:
    # Fail closed: a limiter that cannot count is not a limiter (SEC-12).
    sys.stderr.write(f"rate limiter unavailable: {type(exc).__name__}\n")
    return _unavailable()


def acl_allows(conn, user: accounts.User, route_acl) -> bool:
    """The route check for a signed-in user: "self" needs only the session (the handler
    scopes); a leaf or a tuple of leaves needs one of them held. "anonymous" is never asked
    here: compose_routes allows it only on auth="login", which has no session branch."""
    return route_acl == acl.SELF or accounts.may(conn, user, route_acl)


def _match(method: str, path: str) -> tuple[api.Route | None, bool]:
    """(route, path_known): a known path with another method answers 405."""
    known = False
    for route in api.ROUTES:
        m = route.pattern.match(path)
        if m:
            known = True
            if route.method == method:
                return route, True
    return None, known


class Call:
    """One request: what SEC-12 learned about its caller, and its one DB connection."""

    def __init__(self, scope) -> None:
        self.command = scope["method"]
        self.path = scope["path"]
        self.query = scope["query_string"].decode("latin-1")
        self.headers = Headers(scope=scope)
        self.cookies = security.parse_cookies(self.headers.get("Cookie"))
        self.client_address = scope.get("client")
        self.client_ip = _client_ip(self.headers, self.client_address[0] if self.client_address else None)
        self._rejected = False
        self._conn = None
        self._buckets: list = []
        # The PROXY proving itself says nothing about WHO calls through it, so it has a field
        # of its own; nothing derived from an identity may read `_proxy_trusted`.
        self._authenticated, self._proxy_trusted, self._session = False, False, None
        self._launch_presented = False
        self.revalidated = False

    def _db(self):
        if self._conn is None:
            self._conn = connect()
        return self._conn

    def gate(self) -> api.Response | None:
        """SEC-12 in this order: private limiter, identity, stranger refusal; then OPTIONS."""
        refusal = self._limited()
        if refusal is None:
            self._prove_identity()
            refusal = self._refused_as_a_stranger()
        if refusal is None and self.command == "OPTIONS":
            # No preflight is ever answered: no credentialed CORS anywhere.
            refusal = api.error(405, "method not allowed", code="METHOD_NOT_ALLOWED")
        return refusal

    def _limited(self) -> api.Response | None:
        """Count the PRIVATE buckets (session, launch) of every request but /health.

        Mounted before every route, so a path that does not exist is counted too. The SHARED
        address bucket counts only what failed to authenticate (SEC-12), so one signed-in
        caller cannot lock every stranger behind its address out; `_refused_as_a_stranger`
        counts it.
        """
        if self.path in rate_limit.EXEMPT_PATHS:
            return None
        launch_token = next(iter(security.launch_cookies(self.cookies).values()), None)
        self._buckets = rate_limit.request_buckets(
            address=self.client_ip,
            session_token=self.cookies.get(security.SESSION_COOKIE),
            launch_token=launch_token,
        )
        self._launch_presented = launch_token is not None
        try:
            decision = rate_limit.check(self._db(), [b for b in self._buckets if b.private])
        except Exception as exc:
            return _limiter_unavailable(exc)
        return None if decision.allowed else _too_many(decision.retry_after)

    def _prove_identity(self) -> None:
        """Resolve WHO is calling, before any handler runs: one indexed session lookup, or the
        proxy's secret, with no side effect. The stranger refusal must land before a handler
        derives a password or redeems a single-use launch code (SEC-12).
        """
        if self.path in AUTHZ_PATHS:
            # The secret proves the PROXY, not the caller: as the caller's identity it skipped
            # the shared bucket, and rotating launch cookies got unlimited guesses.
            self._proxy_trusted = _from_proxy(self.headers.get("X-Agento-Proxy-Auth", ""))
            return
        # A route whose PURPOSE is to authenticate has no identity but its own outcome: a
        # session cookie on it would let a signed-in caller guess passwords or launch codes
        # past the address counter (SEC-12).
        route, _ = _match(self.command, self.path)
        if self.path == REDEEM_PATH or (route is not None and route.auth == "login"):
            return
        token = self.cookies.get(security.SESSION_COOKIE)
        if not token:
            return
        try:
            self._session = sessions.lookup_session(self._db(), token)
        except Exception as exc:                      # a lookup that cannot run proves nothing
            sys.stderr.write(f"session lookup failed: {type(exc).__name__}\n")
            return
        self._authenticated = self._session is not None

    def _refused_as_a_stranger(self) -> api.Response | None:
        """Count the SHARED buckets, the only place they are counted, for a caller that proved
        no identity, before any handler (SEC-12).

        A proxy-trusted subrequest comes once per request the proxy handles, so it spends
        nothing; it still reads the HOLD, the only stop on a brute force of a proxy-only route.
        """
        shared = [b for b in self._buckets if not b.private]
        if self._authenticated or not shared:
            return None
        try:
            if self._proxy_trusted:
                retry = rate_limit.held(self._db(), shared)
            else:
                decision = rate_limit.check(self._db(), shared)
                retry = decision.shared_refusal or (
                    0 if decision.allowed else decision.retry_after)
        except Exception as exc:
            return _limiter_unavailable(exc)
        return _too_many(retry) if retry else None

    def _api(self, route: api.Route, body: bytes | api.Response):
        origins = security.Origins.from_env()
        write = self.command in _WRITES
        if write and not security.write_allowed(self.headers, origins):
            return api.error(403, "forbidden", code="FORBIDDEN")
        if isinstance(body, api.Response):
            return body
        req = api.Request(
            method=self.command, path=self.path, headers=self.headers, body=body,
            cookies=self.cookies, origins=origins,
            params=route.pattern.match(self.path).groupdict(),
            # keep_blank_values: `?after=` is present-but-empty, and the route answers 400.
            # Reversed before dict(): `Request.query` documents the FIRST of a repeat.
            query=dict(reversed(parse_qsl(self.query, keep_blank_values=True))),
            client_ip=self.client_ip,
        )
        if route.json_body:
            try:
                req.json = json.loads(body)
            except ValueError:
                return api.error(400, "invalid JSON", code="INVALID_REQUEST")
        resp = self._run(route.handler, req, session=route.auth == "session", write=write, route_acl=route.acl)
        self._rejected = req.rejected
        return resp

    def _internal(self, handler, body: bytes):
        return self._run(handler, api.Request(
            method=self.command, path=self.path, headers=self.headers, body=body,
            cookies=self.cookies, origins=security.Origins.from_env()))

    def _run(self, handler, req: api.Request, *, session=False, write=False, route_acl=None):
        try:
            req.conn = conn = self._db()
            if session:
                # Resolved once, in `_prove_identity`: a second lookup could answer otherwise.
                req.session = self._session
                if req.session is None:
                    return api.error(401, "not signed in", code="AUTH_REQUIRED")
                # Per user, not per token: signing in again does not reset the budget.
                identity = rate_limit.count_identity(conn, req.session.user.id)
                if not identity.allowed:
                    return _too_many(identity.retry_after)
                req.session_token = token = req.cookies.get(security.SESSION_COOKIE)
                if write and not sessions.csrf_valid(token, self.headers.get("X-CSRF-Token")):
                    return api.error(403, "forbidden", code="FORBIDDEN")
                # The role comes from this request's session lookup (the DB), never from the cookie.
                if not acl_allows(conn, req.session.user, route_acl):
                    return api.error(403, "forbidden", code="FORBIDDEN")
            return handler(req)
        except Exception as exc:
            sys.stderr.write(f"{self.command} {self.path} failed: {type(exc).__name__}\n")
            return api.error(500, "internal error", code="INTERNAL_ERROR")

    def _failed_auth(self, status: int) -> bool:
        """Every 401/403 this listener sends feeds the hold, wherever it was decided (SEC-12).

        False when it could NOT be counted: the caller then gets 503, because an uncounted
        failure is a free guess. An authenticated caller's 403 is authorization, not counted.
        """
        # A refused one-time token (reset, invitation) is a failed authentication of this client too.
        if not (status in (401, 403) or self._rejected) or self._authenticated or not self._buckets:
            return True
        if self._proxy_trusted and not self._launch_presented:
            # The proxy asks for every request it forwards; with no launch cookie nothing was
            # guessed, and plain browsing must not place the hold.
            return True
        try:
            rate_limit.record_auth_failure(self._db(), self._buckets)
            return True
        except Exception as exc:
            sys.stderr.write(f"recording a failed authentication failed: {type(exc).__name__}\n")
            return False


async def _read_body(receive, headers, limit: int, json_body: bool,
                     *, multipart: bool = False) -> bytes | api.Response:
    try:
        length = int(headers.get("Content-Length") or 0)
    except ValueError:
        return api.error(400, "bad Content-Length", code="INVALID_REQUEST")
    if length > limit:
        return api.error(413, "body too large", code="BODY_TOO_LARGE")
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if json_body:
        if ctype != "application/json":
            return api.error(400, "Content-Type must be application/json", code="INVALID_REQUEST")
    elif multipart and ctype != "multipart/form-data":
        return api.error(400, "Content-Type must be multipart/form-data", code="INVALID_REQUEST")
    body = b""
    while True:                       # bounded too when the body is chunked, with no length
        message = await receive()
        body += message.get("body", b"")
        if len(body) > limit:
            return api.error(413, "body too large", code="BODY_TOO_LARGE")
        if not message.get("more_body"):
            return body


def _raw(headers) -> list[tuple[bytes, bytes]]:
    return [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers]


async def _write(send, resp: api.Response) -> None:
    """A bytes body is plain text (/health, the authz answers); anything else is JSON."""
    if isinstance(resp.body, bytes):
        ctype, body = "text/plain", resp.body
    else:
        ctype, body = "application/json", b"" if resp.body is None else json.dumps(resp.body).encode()
    length = [] if resp.status == _NOT_MODIFIED else [("Content-Length", str(len(body)))]
    headers = [*resp.headers, ("Content-Type", ctype), *length]
    await send({"type": "http.response.start", "status": resp.status, "headers": _raw(headers)})
    await send({"type": "http.response.body", "body": body})


async def _stream(receive, send, resp: StreamingResponse) -> None:
    """Write frames as they are produced; web/streaming.py has the contract.

    uvicorn drops writes to a closed socket, so a watcher on `http.disconnect` cancels the
    loop. The `finally` closes the generator once, with no `next()` in flight.
    """
    await send({"type": "http.response.start", "status": resp.status, "headers": _raw(resp.headers)})
    frames = iter(resp.frames)
    try:
        async with anyio.create_task_group() as tasks:
            async def watch() -> None:
                while (await receive())["type"] != "http.disconnect":
                    pass
                tasks.cancel_scope.cancel()

            tasks.start_soon(watch)
            while (chunk := await anyio.to_thread.run_sync(next, frames, None,
                                                           limiter=_STREAMS)) is not None:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
            tasks.cancel_scope.cancel()
    except Exception as exc:
        # The headers went out: no 500 is left to send. Log why the body is truncated.
        sys.stderr.write(f"stream failed: {type(exc).__name__}\n")
    finally:
        getattr(resp.frames, "close", lambda: None)()   # a plain iterator has nothing to release


class RegexRoute(BaseRoute):
    """The router's one route: the built-in paths and `api.ROUTES`, read per request, so
    di.json routes keep their raw regex `(?P<id>...)` contract (CODE-5)."""

    def matches(self, scope):
        return (Match.FULL if scope["type"] == "http" else Match.NONE), {}

    async def handle(self, scope, receive, send) -> None:
        call: Call = scope["agento.call"]
        path = call.path
        if path == "/health":
            resp = api.Response(200, b"ok")
        elif path in AUTHZ_PATHS:
            if call._proxy_trusted:             # only the proxy may ask this question
                resp = await anyio.to_thread.run_sync(call._internal, api.authorize_app, b"")
            else:
                resp = _not_the_proxy()
        elif path == REDEEM_PATH:
            body = (await _read_body(receive, call.headers, api.MAX_FORM_BODY, False)
                    if call.command == "POST" else api.error(405, "method not allowed", code="METHOD_NOT_ALLOWED"))
            resp = body if isinstance(body, api.Response) else await anyio.to_thread.run_sync(
                call._internal, api.redeem_launch, body)
        elif path.startswith("/api/"):
            route, known = _match(call.command, path)
            if route is None:
                resp = api.error(405 if known else 404, "method not allowed" if known else "not found",
                                 code="METHOD_NOT_ALLOWED" if known else "NOT_FOUND")
            else:
                # A multipart route brings its own cap; every other route is JSON-only at
                # MAX_JSON_BODY, unchanged (SEC-9).
                body = await _read_body(
                    receive, call.headers,
                    route.multipart_bytes or MAX_JSON_BODY,
                    route.json_body, multipart=route.multipart_bytes > 0)
                resp = await anyio.to_thread.run_sync(call._api, route, body)
                call.revalidated = route.revalidates and resp.status in _REVALIDATED_STATUSES
        else:
            resp = _outside_the_api()
        if isinstance(resp, StreamingResponse):
            await _stream(receive, send, resp)
        else:
            await _write(send, resp)


def _secured(headers: list[tuple[bytes, bytes]], *, revalidated: bool) -> list[tuple[bytes, bytes]]:
    """The response headers with the security headers as this listener sets them: a value a
    handler gave for one of them is dropped, so no route can weaken them (SEC-9)."""
    enforced = _raw([_REVALIDATED if revalidated else _SECURITY_HEADERS[0], *_SECURITY_HEADERS[1:]])
    names = {name for name, _ in enforced}
    return [*(header for header in headers if header[0].lower() not in names), *enforced]


class Sec12:
    """SEC-12 before the router: `Call.gate`, security headers, every 401/403 to `_failed_auth`
    (503 when it cannot count), a `METHOD path status` log without the query (SEC-6), and
    the request's DB connection closed at the end."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # The routes and the exempt and authz names match the undecoded path (CODE-5).
        scope["path"] = scope.get("raw_path", scope["path"].encode()).decode("latin-1")
        call = scope["agento.call"] = Call(scope)
        status, replaced = 0, False

        async def secured(message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": _secured(message["headers"], revalidated=call.revalidated)}
            await send(message)

        async def guarded(message) -> None:
            nonlocal status, replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                status = message["status"]
                if not await anyio.to_thread.run_sync(call._failed_auth, status):
                    status, replaced = 503, True
                    call.revalidated = False
                    await _write(secured, _unavailable())
                    return
            await secured(message)

        try:
            refusal = await anyio.to_thread.run_sync(call.gate)
            if refusal is not None:
                await _write(guarded, refusal)
            else:
                await self.app(scope, receive, guarded)
        finally:
            sys.stderr.write(f"{call.command} {call.path} {status}\n")
            if call._conn is not None:
                call._conn.close()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
              routes=[RegexRoute()])
app.add_middleware(Sec12)


def compose_routes() -> None:
    """Add every enabled module's routes to `api.ROUTES`, install the ACL registry of the same
    module set, and register its observers, once at startup (`module:enable` restarts `web`).

    Every composed route, built-ins too, must name a valid `acl`: a missing or unknown one
    stops `web` here, not at the first request (D-ADMIN-ACL-2, SEC-9)."""
    from agento.framework.bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from agento.framework.module_discovery import module_dirs_by_name
    from agento.framework.module_status import read_module_status
    from agento.framework.route_rules import RouteDeclarationError, acl_error

    from .routes_registry import enabled_dirs, load_module_observers, load_module_routes

    etc = Path("/app/etc") if Path("/app/etc").is_dir() else Path.cwd() / "app" / "etc"
    # The shared discovery carries the extension mount and shadowing rules (PyPI routes too).
    dirs = module_dirs_by_name(CORE_MODULES_DIR, USER_MODULES_DIR)
    routes = [*api.ROUTES, *load_module_routes(etc, dirs)]
    registry = acl.load(enabled_dirs(etc, dirs))
    for route in routes:
        if problem := acl_error(route.acl, registry.resources, auth=route.auth):
            raise RouteDeclarationError(f"route {route.method} {route.pattern.pattern}: {problem}")
    acl.install(registry)
    manifests = i18n.enabled_manifests(dirs, read_module_status(etc / "modules.json"))
    i18n.install(i18n.load(i18n.ordered_sources(manifests)))
    api.install_display(api.display_schema(manifests))
    api.ROUTES[:] = routes
    load_module_observers(etc, dirs)


# The query may carry `cap` or an exchange code: no access log, `Sec12` logs the path (SEC-6).
# No proxy headers: the limiter keys on the socket peer. A stop cuts open streams after 5 s
# (inside the compose grace); the browser resumes from `Last-Event-ID`.
UVICORN_FLAGS = {"log_config": None, "access_log": False, "server_header": False,
                 "proxy_headers": False, "timeout_graceful_shutdown": 5}


def main() -> None:
    compose_routes()
    uvicorn.run(app, host="0.0.0.0", port=8000, **UVICORN_FLAGS)
