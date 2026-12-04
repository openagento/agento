"""Resolution of declared tool-enablement relationships (``requires``).

A ``module.json`` ``tools[]`` entry may declare ``requires: "<other tool>"``, meaning
it is available only if that tool is enabled too. The toolbox enforces the same
declaration in ``registerTools``' gate; this module is the Python side, shared by the
admin Tools screen and ``tool:list`` so neither can drift from the runtime.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from .declared_tools import DynamicTool, ReservedTool, declared_tools


class RequiresMap(dict[str, str | None]):
    """``name -> requires`` (``None`` for a tool with no master) for EVERY declared tool.

    The keys are the declared names, so a chain link that names no declared tool fails closed,
    as the toolbox gate does (``toolChainState`` answers ``undeclared``). ``global_only`` holds the
    connector master switches: their value is read at the default scope only (TBX-2, S24).
    """

    def __init__(self, *args, global_only: Iterable[str] = ()):
        super().__init__(*args)
        self.global_only = frozenset(global_only)


def is_master_switch(tool: dict) -> bool:
    """A ``module_tool`` row with no ``__`` in its name is a connector master switch (S24)."""
    return isinstance(tool, DynamicTool) and "__" not in tool["name"]


def scan_tool_requires(conn=None) -> RequiresMap:
    """Declared ``name -> requires`` for every enabled module's tools.

    Same manifest scan as the admin Tools screen uses for grouping (``scan_modules``
    directly, no ``bootstrap()``), so both see the same relationships the toolbox
    gate enforces. With ``conn``, the ``module_tool`` rows of opted-in modules count too.
    """
    from .bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from .module_discovery import scan_all_modules
    from .module_status import filter_enabled

    # The shared discovery, which carries the container extension mount: a hand-written
    # pair of roots left an installed extension's tool requirements unenforced. A failing
    # scan is NOT caught here: an empty map reports every dependent tool as unblocked, so
    # one malformed extension would silently open the whole gate (SEC-9, fail closed).
    manifests = filter_enabled(scan_all_modules(CORE_MODULES_DIR, USER_MODULES_DIR))
    if conn is not None:
        manifests = declared_tools(conn, manifests)
    return requires_map(manifests)


def requires_map(manifests: Iterable) -> RequiresMap:
    """``name -> requires`` of the manifests' tools, the one reader for every caller.

    A ``ReservedTool`` requires itself: the cycle rule fails it closed here and in the toolbox,
    so it never inherits the enablement key of the connector that holds its name (TBX-2).
    A ``DynamicTool`` that is not ``registrable`` is no key: the toolbox registry does not
    declare it either, so it and every tool that requires it are never available.
    """
    requires: dict[str, str | None] = {}
    global_only: set[str] = set()
    for manifest in manifests:
        for tool in manifest.tools:
            name, req = tool.get("name"), tool.get("requires")
            if not name or (isinstance(tool, DynamicTool) and not tool["registrable"]):
                continue
            if isinstance(tool, ReservedTool):
                requires[name] = name
            else:
                requires[name] = req if isinstance(req, str) and req else None
            if is_master_switch(tool):
                global_only.add(name)
    return RequiresMap(requires, global_only=global_only)


def declared_tool_names(conn=None, *, enabled_only: bool = False) -> set[str]:
    """Tool names declared by ANY discovered module, enabled or not (``enabled_only``: enabled modules only).

    Filesystem only without ``conn``, so a CLI command can reject a typo before it writes a
    config row. A disabled module's manifest tool stays valid: an operator may set it up first.
    With ``conn``, the ``module_tool`` rows of the ENABLED opted-in modules count too: the claim
    and the toolbox read no row of a disabled module, so its row names no tool a run can get.
    Every check of "is this a tool" (CLI, role grants, config writes) goes through this one function.
    """
    from .bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from .module_discovery import scan_all_modules
    from .module_status import filter_enabled

    manifests = scan_all_modules(CORE_MODULES_DIR, USER_MODULES_DIR)
    if enabled_only:
        manifests = filter_enabled(manifests)
    names = {tool["name"] for manifest in manifests for tool in manifest.tools if tool.get("name")}
    if conn is not None:
        names |= {tool["name"] for manifest in declared_tools(conn, filter_enabled(manifests))
                  for tool in manifest.tools if isinstance(tool, DynamicTool)}
    return names


def require_declared_tool(name: str, conn) -> None:
    """Exit with a message when no module declares tool ``name`` (a connector tool counts)."""
    if name not in declared_tool_names(conn):
        raise SystemExit(f"Unknown tool '{name}'. No module declares it (see tool:list).")


def blocked_by(
    name: str, requires: dict[str, str], resolve: Callable[[str], bool]
) -> str | None:
    """The nearest ancestor of ``name`` in the requires chain that is not enabled.

    ``resolve(tool_name)`` reports a tool's OWN resolved value. ``name``'s own value is
    deliberately not considered — that is plain "disabled", not "blocked".

    Fails closed on a cycle by naming the node that closes it: the toolbox gate returns
    false for a cycle, so this must never answer "unblocked". ``module:validate`` rejects
    cycles, making this the defensive path for a manifest that bypassed validation.

    A ``name`` that is no key of ``requires`` (a dynamic tool that waits for review) blocks
    itself, so the admin Tools screen never shows it enabled while the toolbox refuses it.
    """
    if name not in requires:
        return name
    seen = {name}
    current = requires.get(name)
    while current is not None:
        if current in seen or current not in requires or not resolve(current):
            return current
        seen.add(current)
        current = requires.get(current)
    return None


def is_effective(
    name: str, requires: Mapping[str, str | None], resolve: Callable[[str], bool]
) -> bool:
    """Whether ``name`` is actually available: declared, its own value AND its whole chain."""
    return name in requires and resolve(name) and blocked_by(name, requires, resolve) is None


def tool_resolver(conn, svc, requires: RequiresMap, *, strict: bool = False) -> Callable[[str], bool]:
    """``resolve(tool)`` for ``blocked_by``/``is_effective``: the tool's own value through ``svc``.

    A master switch in ``requires.global_only`` reads the default scope only, so a view or
    workspace value cannot turn on a connector that is off globally (TBX-2, S24). The toolbox
    applies the same rule in ``toolChainState``.
    """
    from .config_resolver import ScopedConfigService
    from .scoped_config import Scope

    default_svc = None

    def resolve(tool: str) -> bool:
        nonlocal default_svc
        source = svc
        if tool in requires.global_only:
            if default_svc is None:
                default_svc = ScopedConfigService(conn, Scope.DEFAULT, 0, strict=strict)
            source = default_svc
        return source.get(f"tools/{tool}/is_enabled") == "1"

    return resolve


def is_effective_for_view(conn, name: str, *, agent_view_id: int) -> bool:
    """Whether tool ``name`` is available to one agent_view, as the toolbox gate decides it."""
    return name in effective_tools_for_view(conn, agent_view_id, [name])


def effective_tools_for_view(conn, agent_view_id: int, names: Iterable[str], *,
                             manifests: Iterable | None = None) -> set[str]:
    """The ``names`` available to one agent_view, as the toolbox gate decides it.

    The value resolves agent_view -> workspace -> default through ONE ``ScopedConfigService``.
    The ``requires`` chain comes from the manifests the last ``bootstrap()`` loaded, plus the
    ``module_tool`` rows read fresh, so a hot path (a claim, a poll) does not scan the module
    tree on every call. A caller that already holds those merged declarations passes them as
    ``manifests``, so a claim reads the rows once. Fails closed
    (SEC-9): an unreadable scope level or no bootstrapped manifests raise, never answer
    with a less specific value or an unchecked chain.
    """
    from .bootstrap import get_manifests
    from .config_resolver import ScopedConfigService
    from .scoped_config import Scope

    manifests = list(manifests) if manifests is not None else declared_tools(conn, get_manifests())
    if not manifests:
        raise RuntimeError("no bootstrapped manifests: the requires chain cannot be checked")
    svc = ScopedConfigService(conn, Scope.AGENT_VIEW, agent_view_id, strict=True)
    requires = requires_map(manifests)
    resolve = tool_resolver(conn, svc, requires, strict=True)
    return {name for name in names if is_effective(name, requires, resolve)}
