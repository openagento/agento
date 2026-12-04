"""Declarative ``system.json`` field-value validation, shared by every entry point.

``config:set`` (``cli/config.py``) and the admin editor (``admin/screens/config.py``)
both accept a raw value for a ``system.json`` field, and each used to validate it its
own way — the CLI only ``select``/``multiselect``, the editor only ``integer``/``json``.
A constraint implemented in one and not the other is not a constraint, so a rule that
applies to a raw value lives HERE and both call it.

``maxLength`` is measured in UTF-8 **bytes**, not characters: the limits it guards are
byte limits (a secret travelling through the process environment), so a multibyte value
must not slip past a character count.
"""
from __future__ import annotations

import json
import tomllib

# Free-form text types that can carry a length bound. A `select` value is bounded by
# its options, and `integer`/`json` carry their own type check.
MAX_LENGTH_TYPES = frozenset({"string", "obscure", "textarea"})


def max_length_of(field_def: dict) -> int | None:
    """The field's usable ``maxLength``, or ``None`` when it declares none.

    A malformed declaration is ignored here and reported by ``module:validate``
    instead — the shared validator must never raise on a manifest typo.
    """
    if not isinstance(field_def, dict):
        return None
    if field_def.get("type", "string") not in MAX_LENGTH_TYPES:
        return None
    raw = field_def.get("maxLength")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw


# A native-config passthrough (`"native_config": "json" | "toml"` in system.json) is merged into the
# harness's own file. It must not name an MCP server: the toolbox is the only one of a run (SEC-9),
# and a remote server is a connector.
NATIVE_CONFIG_FORMATS = frozenset({"json", "toml"})
MCP_SERVER_KEYS = ("mcpServers", "mcp_servers")


def mcp_servers_in(native: str | None, value: str) -> bool:
    """True when a passthrough value of the given format has a top-level MCP server key.
    A value that does not parse has none here: the build reports the parse error."""
    if native not in NATIVE_CONFIG_FORMATS or not isinstance(value, str) or not value.strip():
        return False
    try:
        data = json.loads(value) if native == "json" else tomllib.loads(value)
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and any(key in data for key in MCP_SERVER_KEYS)


def validate_field_value(field_def: dict, value: str) -> str | None:
    """Return an error message, or ``None`` when ``value`` is acceptable.

    ``field_def`` is the raw ``system.json`` field dict, or a normalized subset of it
    carrying at least ``type`` plus the constraint keys (what the admin layer passes).
    """
    if isinstance(field_def, dict) and mcp_servers_in(field_def.get("native_config"), value):
        return "This setting must not define MCP servers: add a connector instead"
    limit = max_length_of(field_def)
    if limit is None:
        return None
    size = len((value or "").encode("utf-8"))
    if size > limit:
        return f"Value is {size} bytes, over the {limit}-byte limit for this field"
    return None
