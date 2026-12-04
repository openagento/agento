"""Remove the old ``agent_view/mcp/servers`` rows.

A direct MCP server is gone: the toolbox is the only MCP server of a run, and a remote
server is a connector. This patch prints what each row held (view, server name, URL host;
never a header or an env value) so an operator can make a connector, then deletes the rows.
There is no auto-import: a stored header may hold a secret.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
PATH = "agent_view/mcp/servers"


def _summary(value) -> list[str]:
    try:
        servers = json.loads(value)
    except (TypeError, ValueError):
        return ["(unreadable value)"]
    if not isinstance(servers, dict):
        return ["(unreadable value)"]
    lines = []
    for name, spec in servers.items():
        host = ""
        if isinstance(spec, dict) and isinstance(spec.get("url"), str):
            try:
                host = urlsplit(spec["url"]).hostname or ""
            except ValueError:
                host = ""  # a bad URL must not stop the delete; omit the host
        lines.append(f"{name} {host}".strip())
    return lines


class RemoveDirectMcpServers:
    def require(self):
        return []

    def apply(self, conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT scope, scope_id, value FROM core_config_data WHERE path = %s", (PATH,)
            )
            for row in cur.fetchall():
                scope, scope_id, value = (
                    (row["scope"], row["scope_id"], row["value"]) if isinstance(row, dict) else row
                )
                for line in _summary(value):
                    logger.warning(
                        "Removed direct MCP server (%s,%s): %s. Add it as a connector.",
                        scope, scope_id, line,
                    )
            cur.execute("DELETE FROM core_config_data WHERE path = %s", (PATH,))
        conn.commit()
