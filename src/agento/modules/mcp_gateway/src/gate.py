"""The Python twin of the toolbox ``dynamicToolGate.many`` (gateway.js): which ``module_tool`` rows of this
module a run can call. A tool is callable only while its connector exists, its last sync is of the current config
(``synced_revision = config_revision``) and, for a tool with ``__``, a ``mcp_connector_tool`` row binds it.
``framework/declared_tools.py`` calls it through the di.json ``dynamic_tool_gates`` section, so the Python
availability and the toolbox registry apply ONE rule (SEC-9)."""
from __future__ import annotations


class ConnectorGate:
    def accepted(self, conn, rows: list[dict]) -> set[str]:
        """The names of ``rows`` (``id``, ``tool_name``, ``requires``) this gate accepts. Two reads for any count."""
        if not rows:
            return set()
        with conn.cursor() as cur:
            cur.execute("SELECT identifier FROM mcp_connector WHERE synced_revision = config_revision")
            synced = {r["identifier"] for r in cur.fetchall()}
            ids = [r["id"] for r in rows if "__" in r["tool_name"]]
            bound: dict[int, str] = {}
            if ids:
                cur.execute("SELECT t.module_tool_id, c.identifier FROM mcp_connector_tool t JOIN mcp_connector c"
                            " ON c.id = t.connector_id WHERE t.module_tool_id IN (" + ", ".join(["%s"] * len(ids)) + ")", ids)
                bound = {int(r["module_tool_id"]): r["identifier"] for r in cur.fetchall()}
        # The binding must be the connector the tool's `requires` names (the per-call join says the same).
        # `requires` falls back to the name only when it is None (the JS `??`): an empty string is kept.
        def owner(r: dict) -> str:
            return r["requires"] if r["requires"] is not None else r["tool_name"]

        return {r["tool_name"] for r in rows
                if owner(r) in synced and ("__" not in r["tool_name"] or bound.get(int(r["id"])) == owner(r))}
