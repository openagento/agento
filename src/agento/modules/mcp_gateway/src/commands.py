"""CLI ``connector:*`` (plan §7). Credential-free: a token or a secret header value is read from stdin (piped) or
``getpass``, never from argv. The CLI is the operator, so it holds every right; the actor of the change log is
``service:cli``. The same service functions as the panel and the cron."""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from functools import cache
from pathlib import Path
from typing import NoReturn

from agento.framework.cli.runtime import _load_framework_config
from agento.framework.db import get_connection_or_exit

from . import service

CLI_ACTOR = "service:cli"
CRON_ACTOR = "service:cron:mcp_gateway"


@cache
def _catalog() -> dict:
    """The panel's own English texts: one catalog for the panel and the CLI (no second list of sentences)."""
    return json.loads((Path(__file__).parent.parent / "i18n" / "en.json").read_text())


def _sentence(code: str, params: dict | None = None, fallback: str = "") -> str:
    text = _catalog().get(f"error.{code}")
    if text is None:
        return fallback or code
    try:
        return text.format(**(params or {}))
    except (KeyError, IndexError):
        return text


def _fail(message: str) -> NoReturn:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _secret(prompt: str) -> str:
    """One secret: a prompt on a terminal, else one line of stdin. Never argv."""
    if sys.stdin.isatty():
        return getpass.getpass(f"{prompt}: ")
    return sys.stdin.readline().rstrip("\r\n")


def _headers(pairs: list[str]) -> list[dict]:
    out = []
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep:
            _fail(f"--header '{pair}' must be NAME=VALUE")
        out.append({"name": name, "value": value, "secret": False})
    return out


def _find(conn, identifier: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM mcp_connector WHERE identifier = %s", (identifier,))
        row = cur.fetchone()
    conn.commit()
    if not row:
        _fail(f"connector '{identifier}' not found")
    return row["id"]


class _Command:
    shortcut = ""

    def execute(self, args: argparse.Namespace) -> None:
        db_config, _, _ = _load_framework_config()
        conn = get_connection_or_exit(db_config)
        try:
            self.run(conn, args)
        except service.ConnectorError as exc:
            _fail(_sentence(exc.code, exc.params, str(exc)))
        finally:
            conn.close()


def _report(label: str, result: service.DiscoveryResult) -> bool:
    """Print one result; the caller ends with exit code 1 when any was not ok."""
    if result.ok:
        detail = ", ".join(f"{k}={v}" for k, v in result.body.items() if k != "skipped")
        print(f"{label}: ok" + (f" ({detail})" if detail else ""))
        for skipped in result.body.get("skipped", []):
            print(f"  skipped {skipped['remoteName']}: {skipped['reason']}")
    else:
        print(f"{label}: failed. {_sentence(result.code or '')}")
    return result.ok


def _exit_unless(*ok: bool) -> None:
    if not all(ok):
        sys.exit(1)


class ConnectorAddCommand(_Command):
    name = "connector:add"
    shortcut = "con:ad"
    help = "Add a connector (a remote MCP server) and read its tools. A token is read from stdin or a prompt"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("identifier", help="2 to 16 chars: a-z, 0-9, _ ; the tool name prefix")
        parser.add_argument("--name", required=True)
        parser.add_argument("--url", required=True)
        parser.add_argument("--auth", choices=service.AUTH_TYPES, default="none")
        parser.add_argument("--header", action="append", default=[], metavar="NAME=VALUE", help="A public header")
        parser.add_argument("--secret-header", action="append", default=[], metavar="NAME",
                            help="A secret header; its value is read from stdin or a prompt (in the order given)")

    def run(self, conn, args) -> None:
        headers = _headers(args.header)
        token = _secret("Bearer token") if args.auth == "bearer" else None
        headers += [{"name": n, "value": _secret(f"Value of {n}"), "secret": True} for n in args.secret_header]
        created = service.create_connector(conn, {
            "identifier": args.identifier, "name": args.name, "url": args.url, "auth_type": args.auth,
            "headers": headers, "bearer_token": token}, actor=CLI_ACTOR)
        print(f"Added connector {created['identifier']} (id {created['id']}). It is on. Its tools stay off until you enable them.")
        _exit_unless(_report("sync", service.discover(conn, created["id"], "sync", actor=CLI_ACTOR)))


class ConnectorListCommand(_Command):
    name = "connector:list"
    shortcut = "con:li"
    help = "List connectors"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        pass

    def run(self, conn, args) -> None:
        for c in service.list_connectors(conn):
            print(f"{c['identifier']:<16} {c['status']:<10} {'on ' if c['enabled'] else 'off'} tools={c['tool_count']:<3} "
                  f"{c['host']} synced={c['last_synced_at'] or '-'}")


class ConnectorUpdateCommand(_Command):
    name = "connector:update"
    shortcut = "con:up"
    help = "Change a connector's name, URL or public headers (a new origin clears its secrets)"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("identifier")
        parser.add_argument("--name")
        parser.add_argument("--url")
        parser.add_argument("--header", action="append", default=None, metavar="NAME=VALUE",
                            help="Replace the public headers with these (repeat; none given keeps them)")

    def run(self, conn, args) -> None:
        body = {k: v for k, v in {"name": args.name, "url": args.url}.items() if v is not None}
        if args.header is not None:
            body["headers"] = _headers(args.header)
        cid = _find(conn, args.identifier)
        before = service.get_connector(conn, cid)
        after = service.update_connector(conn, cid, body, actor=CLI_ACTOR)
        print(f"Updated {after['identifier']}.")
        if (after["url"], after["public_headers"]) != (before["url"], before["public_headers"]):
            _exit_unless(_report("sync", service.discover(conn, cid, "sync", actor=CLI_ACTOR)))


class ConnectorDeleteCommand(_Command):
    name = "connector:delete"
    shortcut = "con:de"
    help = "Delete a connector, its tools, their enable keys and catalog rows"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("identifier")

    def run(self, conn, args) -> None:
        cid = _find(conn, args.identifier)
        impact = service.delete_impact(conn, cid)
        service.delete_connector(conn, cid, actor=CLI_ACTOR)
        print(f"Deleted {args.identifier}: {impact['tool_count']} tool(s); {impact['agent_views']} agent_view(s) had one enabled.")


class ConnectorTestCommand(_Command):
    name = "connector:test"
    shortcut = "con:te"
    help = "Open a session and list the tools; stores no tool"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("identifier")

    def run(self, conn, args) -> None:
        _report("test", service.discover(conn, _find(conn, args.identifier), "test", actor=CLI_ACTOR))  # a test only reports: exit 0, as before


class ConnectorSyncCommand(_Command):
    name = "connector:sync"
    shortcut = "con:sy"
    help = "Refresh the tools of a connector; with no identifier, of every enabled connector (the hourly cron)"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("identifier", nargs="?")
        parser.add_argument("--cron", action="store_true", help="Log as the cron actor")

    def run(self, conn, args) -> None:
        actor = CRON_ACTOR if args.cron else CLI_ACTOR
        if args.identifier:
            ok = _report("sync", service.discover(conn, _find(conn, args.identifier), "sync", actor=actor))
            if not args.cron:
                _exit_unless(ok)
            return
        done = [_report(identifier, result) for identifier, result in service.sync_all_enabled(conn, actor=actor)]
        if not args.cron:  # the hourly run reports each failure in its log and stays green: a down server is not a cron fault
            _exit_unless(*done)


class _Switch(_Command):
    enabled = True

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("identifier")

    def run(self, conn, args) -> None:
        service.set_enabled(conn, _find(conn, args.identifier), self.enabled, actor=CLI_ACTOR)
        print(f"{args.identifier}: {'enabled' if self.enabled else 'disabled'}. Each tool still has its own switch.")


class ConnectorEnableCommand(_Switch):
    name = "connector:enable"
    shortcut = "con:en"
    help = "Switch a connector on (its master tool); enable its tools with tool:enable"


class ConnectorDisableCommand(_Switch):
    name = "connector:disable"
    shortcut = "con:di"
    help = "Switch a connector off at once"
    enabled = False
