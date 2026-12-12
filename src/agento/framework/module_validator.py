"""Module validation — checks module structure and manifest integrity."""
from __future__ import annotations

import ast
import json
import os
import re
from collections.abc import Collection, Iterable
from pathlib import Path

from . import i18n
from .access import acl
from .config_validation import MAX_LENGTH_TYPES

# The job-type grammar is the registry's, not a second copy of it (PRD E3-E5 §4.2).
from .job_types import BUILTIN_JOB_TYPES
from .job_types import JOB_TYPE_GRAMMAR as _JOB_TYPE_GRAMMAR

# `is_confined_class_path` is the single source of truth for "inside the module" —
# the validator reports at setup time what the loader refuses at boot.
from .module_loader import is_confined_class_path
from .route_rules import declaration_error, route_key
from .tool_catalog import BUILTIN_LABEL_KEYS, STUB_IN_TEST

# `{module/field}` — the same shape the toolbox interpolates (config-tests.js).
# Keep the `/` separator out of the segment class so it matches unambiguously;
# folding it in gives two ways to consume each `/` and triggers exponential
# backtracking (CodeQL: inefficient regular expression).
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+(?:/[a-z0-9_-]+)+)\}", re.IGNORECASE)

REQUIRED_MANIFEST_FIELDS = {"name", "version", "description"}
# Full-access adapter types must carry their capability in the tool NAME. Tool enablement is
# keyed by name (`tools/<name>/is_enabled`) and records nothing about capability, so promoting
# an already-enabled read-only tool by editing its type in place would inherit the old grant.
#
# The mapping is enforced in BOTH directions, and only the pair makes promotion a rename:
#   1. a full-access type MUST use its suffix, and
#   2. the suffix is RESERVED — no other type may use it, so a read-only tool cannot squat the
#      name first and be escalated later by an edit to its `type` alone.
# Mirrored at runtime by the toolbox mysql adapter. Note this binds a NAME to a capability, not
# a grant to a capability: an is_enabled row left behind by a deleted full-access tool of the
# same name would still apply if that name is reused.
FULL_ACCESS_TOOL_NAME_SUFFIXES = {"mysql_root": "_root"}
RESERVED_TOOL_NAME_SUFFIXES = frozenset(FULL_ACCESS_TOOL_NAME_SUFFIXES.values())
VALID_FIELD_TYPES = {"string", "integer", "boolean", "obscure", "select", "multiselect", "json", "textarea"}
# The only `access` values that mean anything. Every other spelling is a typo, and a typo
# here reads as "unrestricted" — the field the author meant to hide becomes resolvable.
# `operator_only`: the panel never sets or deletes the field (a value that picks where account mail
# and its tokens go); `config:set` still can (SEC-7).
VALID_ACCESS_VALUES = {"toolbox_only", "operator_only"}
# A tool registered by `server.tool('<name>', …)` in a module's toolbox JS but absent from
# module.json `tools[]` is invisible on the admin Tools screen and in `tool:list` (both
# enumerate manifests only), so its `tools/<name>/is_enabled` key can never be flipped there.
# Only string-literal names are statically knowable; names computed at runtime (upstream MCP
# passthrough) are covered by the runtime drift WARN in registerTools.
_TOOL_NAME_FORM = re.compile(r"[a-z][a-z0-9_]*")
_TOOL_DEFAULT_KEY = re.compile(r"tools/([a-z][a-z0-9_]*)/(?:is_enabled|sensitive)")
# Canonical identity-type form (fits ingress_identity.identity_type VARCHAR(32)); rejects
# whitespace / control chars / wrong shape that a bare "non-empty ≤32" check would let through.
_IDENTITY_TYPE_FORM = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _skip_js_string(src: str, i: int) -> int:
    """Index just past the string or template literal that starts at ``i``."""
    quote = src[i]
    i += 1
    n = len(src)
    while i < n:
        if src[i] == "\\":
            i += 2
            continue
        if src[i] == quote:
            return i + 1
        i += 1
    return n


def _skip_ws_and_comments(src: str, i: int) -> int:
    """Index of the next character that is neither whitespace nor a comment."""
    n = len(src)
    while i < n:
        if src[i] in " \t\r\n":
            i += 1
        elif src.startswith("//", i):
            nl = src.find("\n", i)
            i = n if nl == -1 else nl + 1
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            return i
    return n


def _match_server_tool_call(src: str, i: int) -> int | None:
    """If a real ``server.tool(`` call starts at ``i``, the index just past ``(``.

    Requires an identifier boundary before ``server`` so ``mockserver.tool(`` does
    not match, while ``this.server.tool(`` still does. Tolerates whitespace and
    comments between ``tool`` and ``(``.
    """
    if not src.startswith("server", i):
        return None
    # `#` guards a private field: `this.#server.tool(...)` is not the framework's server.
    if i > 0 and (src[i - 1].isalnum() or src[i - 1] in "_$#"):
        return None
    j = _skip_ws_and_comments(src, i + len("server"))
    if j >= len(src) or src[j] != ".":
        return None
    j = _skip_ws_and_comments(src, j + 1)
    if not src.startswith("tool", j):
        return None
    j += len("tool")
    if j < len(src) and (src[j].isalnum() or src[j] in "_$"):
        return None   # e.g. `server.tools(` / `server.toolFoo(`
    j = _skip_ws_and_comments(src, j)
    if j >= len(src) or src[j] != "(":
        return None
    return j + 1


def _scan_server_tool_literals(src: str) -> list[str]:
    """Literal first arguments of ``server.tool(`` calls, best-effort.

    Skips comments and string/template literals, requires an identifier boundary before
    ``server``, and accepts the quoted argument only when ``,`` or ``)`` follows.

    On any other ``/`` it stops scanning that LINE. Deciding whether a ``/`` is division or the
    start of a regex literal is a full lexical-goal problem — ASI, brace grammar, postfix
    operators and the enclosing construct all feed it — so no token heuristic settles it, and
    three successive attempts here were each defeated by valid JavaScript. Since this feeds a
    FATAL ``setup:upgrade`` error, the only acceptable failure direction is a miss: giving up on
    the line cannot invent a tool, and cannot wrongly abort somebody's upgrade.

    Consequences, both deliberate: a registration sharing a line with a ``/`` is not reported, and
    neither are dynamic names (``server.tool(name, …)``, a template literal, a concatenation). The
    exact check is ``toolbox/tests/tool-declaration.test.js``, which executes ``register()``; the
    runtime drift WARN is the backstop for a deployment's own modules.
    """
    names: list[str] = []
    n = len(src)
    # A leading `#!` hashbang is a comment for the whole first line (valid in ES modules).
    i = 0
    if src.startswith("#!"):
        nl = src.find("\n")
        i = n if nl == -1 else nl + 1
    while i < n:
        c = src[i]

        if c == "/" and i + 1 < n and src[i + 1] == "/":
            nl = src.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            end_c = src.find("*/", i + 2)
            i = n if end_c == -1 else end_c + 2
            continue
        if c in "'\"`":
            i = _skip_js_string(src, i)
            continue
        if c == "/":
            # Ambiguous: division or a regex. Abandon the line rather than risk a false error.
            nl = src.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue

        after_paren = _match_server_tool_call(src, i)
        if after_paren is None:
            i += 1
            continue

        arg = _skip_ws_and_comments(src, after_paren)
        if arg < n and src[arg] in "'\"":
            end_s = _skip_js_string(src, arg)
            candidate = src[arg + 1:end_s - 1] if end_s > arg + 1 else ""
            # Only a COMPLETE literal argument counts: anything other than ',' or ')' next means
            # the name is an expression (concatenation, method call, ...).
            following = _skip_ws_and_comments(src, end_s)
            if following < n and src[following] in ",)" and _TOOL_NAME_FORM.fullmatch(candidate):
                names.append(candidate)
            i = end_s
        else:
            i = after_paren

    return names


def _literal_server_tool_names(module_dir: Path) -> dict[str, str]:
    """Map literal ``server.tool('<name>')`` name -> the toolbox file registering it."""
    found: dict[str, str] = {}
    toolbox_dir = module_dir / "toolbox"
    if not toolbox_dir.is_dir():
        return found
    for js in sorted(toolbox_dir.glob("*.js")):
        for name in _scan_server_tool_literals(js.read_text()):
            found.setdefault(name, js.name)
    return found


def effective_declarations(module_dir: Path, manifest: dict) -> dict:
    """What the loader actually loads as ``provides`` — di.json, else module.json.

    ``module_loader.scan_modules`` reads ``_read_json(di.json) or data["provides"]``, so an
    absent, unreadable OR EMPTY di.json falls back to the manifest. Every reader below goes
    through this one helper: a reader with its own fallback validates a source nothing
    loads, and lets the other source through unchecked.
    """
    di = _read_json_quietly(Path(module_dir) / "di.json")
    provides = di or manifest.get("provides")
    return provides if isinstance(provides, dict) else {}


def job_type_declarations(module_dir: Path, manifest: dict) -> list[str]:
    """The job types a module declares, read the way bootstrap reads them.

    ``module_loader`` takes ``di.json`` when it exists and falls back to module.json's
    ``provides``; validating the other source would check a file nothing loads.

    Its own ``job_types`` key, not the ``type`` of a ``workflows`` entry: a module
    providing a workflow for ``cron`` is REPLACING a built-in's workflow, which is
    shipped behaviour (``modules/jira_periodic_tasks``), not declaring a new type.
    """
    provides = effective_declarations(module_dir, manifest)
    declared = provides.get("job_types")
    if not isinstance(declared, list):
        return []
    return [v for v in declared if isinstance(v, str) and v]



def route_declarations(module_dir: Path, manifest: dict) -> list[dict]:
    """The routes a module declares, read the way the route registry reads them."""
    provides = effective_declarations(module_dir, manifest)
    declared = provides.get("routes")
    return declared if isinstance(declared, list) else []


def declaration_shape_errors(module_dir: Path, manifest: dict) -> list[str]:
    """The CONTAINER and element types of the three declaration keys, when each is present.

    The three readers above deliberately mirror the loader, which is lenient: a malformed
    declaration reads as an absent one so a bad manifest cannot crash bootstrap. That
    leniency must not reach validation, or `"job_types": "conversation"`, `"routes": {}` and
    `"execution_hooks": []` all pass `module:validate` and then fail or silently do nothing at
    web/consumer startup - which is the pre-install gate not gating (PRD E3-E5 §11, §4.2).

    Present means checked; absent means absent. A key nobody wrote is not an error.
    """
    provides = effective_declarations(module_dir, manifest)
    errors: list[str] = []
    if "job_types" in provides:
        declared = provides["job_types"]
        if not isinstance(declared, list):
            errors.append("di.json: 'job_types' must be a list of strings")
        else:
            errors += [f"di.json: job type {v!r} is not a non-empty string"
                       for v in declared if not (isinstance(v, str) and v)]
    if "routes" in provides and not isinstance(provides["routes"], list):
        errors.append("di.json: 'routes' must be a list of route declarations")
    if "acl_resources" in provides:
        errors.append("di.json: 'acl_resources' is not read; declare operations in acl.json 'operations'")
    if "execution_hooks" in provides:
        declared = provides["execution_hooks"]
        if not isinstance(declared, dict):
            errors.append("di.json: 'execution_hooks' must be an object of seam -> class path")
        else:
            errors += [f"di.json: execution hook {k!r} must map a string seam to a string "
                       "class path"
                       for k, v in declared.items()
                       if not (isinstance(k, str) and isinstance(v, str))]
    return errors


def validate_route_grammar(module_name: str, routes: Iterable[object],
                           acl_ids: Collection[str]) -> list[str]:
    """Per-module: the declaration grammar, the module's own `/api/<name>/` prefix, and
    no duplicate inside one manifest.

    The prefix rule is what keeps a module off every built-in path - none of them lives
    under another module's name - and it is also why there is no cross-module collision
    pass here: two modules cannot name one path (PRD E3-E5 §11).
    """
    errors: list[str] = []
    seen: set[str] = set()
    for route in routes:
        problem = declaration_error(module_name, route, acl_ids)
        if problem is not None:
            errors.append(f"di.json: {problem}")
            continue
        key = route_key(route)
        if key in seen:
            errors.append(f"di.json: route '{key}' is declared twice")
        seen.add(key)
    return errors


def validate_job_type_grammar(job_types: Iterable[str]) -> list[str]:
    """Per-module: the identifier grammar, and no redeclaring a built-in (PRD E3-E5 §4.2)."""
    errors: list[str] = []
    for value in job_types:
        if value in BUILTIN_JOB_TYPES:
            errors.append(
                f"di.json: job type '{value}' is a framework built-in and cannot be redeclared"
            )
        elif not _JOB_TYPE_GRAMMAR.match(value):
            errors.append(
                f"di.json: job type '{value}' is invalid — lowercase letters and underscores, "
                "starting with a letter, at most 32 characters"
            )
    return errors


def validate_job_types(
    declarations: Iterable[tuple[str, list[str]]],
) -> dict[str, list[str]]:
    """Cross-manifest job-type collisions. Returns ``{module_name: [errors]}``.

    ``job.type`` is one column and one registry: two modules claiming one value would
    have the load order decide whose workflow runs a job. Same-module duplicates are
    harmless (one value, one registration), so only CROSS-module collisions are reported.
    """
    results: dict[str, list[str]] = {}
    owner: dict[str, str] = {}
    for module_name, job_types in declarations:
        for value in job_types:
            other = owner.get(value)
            if other is not None and other != module_name:
                results.setdefault(module_name, []).append(
                    f"di.json: job type '{value}' is already declared by module '{other}'"
                )
                continue
            owner.setdefault(value, module_name)
    return results


def execution_hook_declarations(module_dir: Path, manifest: dict) -> dict[str, str]:
    """The `execution_hooks` a module declares, read the way bootstrap reads them."""
    provides = effective_declarations(module_dir, manifest)
    declared = provides.get("execution_hooks")
    if not isinstance(declared, dict):
        return {}
    return {k: v for k, v in declared.items() if isinstance(k, str) and isinstance(v, str)}


def validate_execution_hooks(
    declarations: Iterable[tuple[str, dict[str, str]]],
) -> dict[str, list[str]]:
    """At most one implementation of each execution seam, across every module (§5.1).

    Checked here rather than at load time because a second provider is a deployment
    mistake, not a runtime condition: `setup:upgrade` must refuse it before it applies a
    single schema change, and the load-time raise is the second line of defence.
    """
    from .execution_hooks import SEAMS

    results: dict[str, list[str]] = {}
    owner: dict[str, str] = {}
    for module_name, hooks in declarations:
        for seam in hooks:
            if seam not in SEAMS:
                results.setdefault(module_name, []).append(
                    f"di.json: unknown execution hook '{seam}' — one of {', '.join(sorted(SEAMS))}"
                )
                continue
            other = owner.get(seam)
            if other is not None and other != module_name:
                results.setdefault(module_name, []).append(
                    f"di.json: execution hook '{seam}' is already provided by module '{other}'"
                )
                continue
            owner.setdefault(seam, module_name)
    return results


# Seams that still load but are going away (CODE-5, ROADMAP.md). A warning, not an error:
# a module that declares one keeps working until the removal release.
DEPRECATED_EXECUTION_HOOKS = {
    "resume_session_resolver": "the framework resumes the latest earlier turn of the job's "
                               "thread line itself (framework/threads.py)",
}


def deprecation_warnings(module_dir: Path) -> list[str]:
    """What `module:validate` warns about in one module. Never fails the validation."""
    manifest = _read_json_quietly(Path(module_dir) / "module.json")
    hooks = execution_hook_declarations(module_dir, manifest if isinstance(manifest, dict) else {})
    return [f"di.json: execution hook '{seam}' is deprecated, removed in the next minor "
            f"release: {why}"
            for seam, why in DEPRECATED_EXECUTION_HOOKS.items() if seam in hooks]


def validate_config_defaults(module_dir: Path) -> list[str]:
    """Every numeric ``config.json`` default is inside its ``system.json`` bounds (SEC-9).

    There is no second default to fall back to - ``system.json`` carries field metadata
    only - so the runtime substitution that protects a limiter from an out-of-bounds ENV
    or legacy DB row lands on THIS value. That makes it the one that has to be checked
    statically, before ``setup:upgrade`` touches the database.
    """
    from .config_schema import numeric_bound_error

    module_dir = Path(module_dir)
    system = _read_json_quietly(module_dir / "system.json")
    config = _read_json_quietly(module_dir / "config.json")
    if not isinstance(system, dict) or not isinstance(config, dict):
        return []

    errors: list[str] = []
    for field_name, field_def in system.items():
        if not isinstance(field_def, dict) or field_def.get("type") not in ("integer", "number"):
            continue
        if field_def.get("min") is None and field_def.get("max") is None:
            continue
        if field_name not in config:
            # A bounded field with no default has nothing to fall back to: resolve_field
            # raises rather than serving an unvalidated value, so catch it here instead.
            errors.append(
                f"config.json: bounded field '{field_name}' has no default; "
                "a bounded field must ship the value its fallback uses"
            )
            continue
        error = numeric_bound_error(field_name, field_def, config[field_name])
        if error is not None:
            errors.append(f"config.json: {error}")
    return errors


_LEGACY_PATH_FORM = re.compile(r"[a-z0-9_-]+(?:/[a-z0-9_-]+)+", re.IGNORECASE)


def _legacy_paths_errors(module_name: str, field_name: str, value: object) -> list[str]:
    """`legacy_paths`: the other-module config paths a field replaces, read by the framework (CODE-5)."""
    where = f"system.json: field '{field_name}' legacy_paths"
    if not isinstance(value, list) or not value:
        return [f"{where} must be a non-empty list of 'module/path' strings"]
    errors = []
    for path in value:
        if not isinstance(path, str) or not _LEGACY_PATH_FORM.fullmatch(path):
            errors.append(f"{where} entry {path!r} is not a 'module/path' string")
        elif path.split("/", 1)[0] == module_name:
            errors.append(f"{where} entry {path!r} names the module itself")
    return errors


def _read_json_quietly(path: Path) -> object | None:
    """Parse a JSON file, or None. Malformed JSON is reported by its own check."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return None


def validate_tool_namespace(
    declarations: Iterable[tuple[str, list]],
) -> dict[str, list[str]]:
    """Cross-manifest tool-namespace checks. Returns ``{module_name: [errors]}``.

    Enablement is keyed by tool NAME alone (``tools/<name>/is_enabled``) and every
    module's ``config.json`` defaults are merged by literal path, so two modules
    sharing a tool name would share one switch and let merge order decide whose
    default wins.

    Takes ``(module_name, tools_list)`` pairs rather than reading the filesystem, so
    ``validate_all`` (parsed JSON) and ``setup:upgrade`` (``ModuleManifest.tools``)
    run the SAME check. That matters: ``setup._validate_manifests`` validates one
    module at a time and would otherwise never see a collision.

    Same-module duplicates are reported by ``_validate_module`` (so a scoped
    ``module:validate <name>`` catches them); this pass reports CROSS-module
    collisions only, so a duplicate is never reported twice.
    """
    from .declared_tools import key_identity

    results: dict[str, list[str]] = {}
    # By key identity: `GW` and `gw` resolve one ENV switch, so they are one name (TBX-2).
    name_owner: dict[str, str] = {}

    for module_name, tools in declarations:
        if not isinstance(tools, list):
            continue
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            tool_name = tool.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                continue
            other = name_owner.get(key_identity(tool_name))
            if other is not None and other != module_name:
                results.setdefault(module_name, []).append(
                    f"module.json: tool name '{tool_name}' is also declared by module "
                    f"'{other}' — tool names must be globally unique (enablement is keyed "
                    "by name alone)"
                )
            else:
                name_owner[key_identity(tool_name)] = module_name

    return results


def is_core_module(module_dir: Path) -> bool:
    from .bootstrap import CORE_MODULES_DIR

    return module_dir.resolve().parent == Path(CORE_MODULES_DIR).resolve()


def _declared_tool_names(tools: list) -> set[str]:
    """Names declared in a manifest's ``tools[]`` (ignoring malformed entries)."""
    return {
        str(t["name"]) for t in tools
        if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]
    }


def _resolve_class_path(module_dir: Path, class_path: str) -> bool:
    """Check if a di.json/events.json class path resolves to an existing .py file.

    Class path format: 'src.commands.hello.HelloCommand'
    -> check if {module_dir}/src/commands/hello.py exists.
    """
    # A non-string reaches here from a hand-edited manifest ("class": 7, [], {}). `.rsplit`
    # would raise AttributeError and abort the whole validation run, so the caller's type
    # check reports it instead and this stays total.
    if not isinstance(class_path, str) or not is_confined_class_path(module_dir, class_path):
        return False
    parts = class_path.rsplit(".", 1)
    if len(parts) < 2:
        return False
    module_path = parts[0]
    file_path = module_dir / (module_path.replace(".", "/") + ".py")
    return file_path.is_file()


def _placeholders_in(node) -> set[str]:
    """Every `{module/field}` anywhere in a declaration, including nested ones."""
    if isinstance(node, str):
        return set(_PLACEHOLDER_RE.findall(node))
    if isinstance(node, list):
        return set().union(*(_placeholders_in(v) for v in node)) if node else set()
    if isinstance(node, dict):
        return set().union(*(_placeholders_in(v) for v in node.values())) if node else set()
    return set()


def _validate_field_tester(
    module_dir: Path,
    module_name: str,
    field_name: str,
    raw,
    system_fields: set[str],
) -> list[str]:
    """Validate one field's ``tester`` declaration. Reports, never raises.

    A bare string names a probe the module exports from its ``toolbox/``
    directory; that export lives in JavaScript, so it is checked by
    ``src/agento/toolbox/tests/config-test-declaration.test.js`` and refused at
    run time (``UNKNOWN_TESTER``) rather than guessed at here.
    """
    from .config_test.protocols import (
        BUILTIN_TOOLBOX_KINDS,
        KIND_LOCAL,
        KIND_TOOLBOX,
        REQUIRED_SPEC_FIELDS,
    )

    where = f"system.json: field '{field_name}'"
    known = ", ".join(sorted((*BUILTIN_TOOLBOX_KINDS, KIND_LOCAL, KIND_TOOLBOX)))

    # `bool` before `str`: `True` is not a name, and `isinstance(True, int)`
    # makes a naive numeric check miss it.
    if isinstance(raw, bool) or not isinstance(raw, (str, dict)):
        return [f"{where} 'tester' must be a probe name or an object with a 'kind'"]
    if isinstance(raw, str):
        return [] if raw.strip() else [f"{where} 'tester' must not be empty"]

    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        return [f"{where} 'tester' object needs a non-empty 'kind' (one of: {known})"]

    errors: list[str] = []
    if kind == KIND_LOCAL:
        class_path = raw.get("class")
        if not isinstance(class_path, str) or not class_path:
            errors.append(f"{where} tester kind 'local' needs a 'class'")
        elif not is_confined_class_path(module_dir, class_path):
            # Checked, not trusted: `_resolve_class_path` joins the dotted path
            # onto module_dir with a plain replace, so a segment like `..` or an
            # empty one ("..src.t.T") resolves OUTSIDE the module — which is the
            # opposite of what "the class must live in the declaring module"
            # promises. This is the only declaration form that names Python to
            # import, so it is the only one that needs the check.
            errors.append(
                f"{where} tester class '{class_path}' must be a dotted path to a "
                f"module inside '{module_dir.name}' and end in a class name"
            )
        elif not _resolve_class_path(module_dir, class_path):
            errors.append(
                f"{where} tester class '{class_path}' does not resolve to a .py file"
            )
    elif kind == KIND_TOOLBOX:
        # The explicit form of the bare-string sugar: `"tester": "graph_credentials"`
        # and `{"kind": "toolbox", "name": "graph_credentials"}` are one
        # declaration, and the toolbox runs both. Rejecting the explicit one here
        # let `module:validate` fail a declaration the runtime accepts.
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{where} tester kind 'toolbox' needs a non-empty 'name'")
    elif kind in BUILTIN_TOOLBOX_KINDS:
        for required in REQUIRED_SPEC_FIELDS.get(kind, ()):
            value = raw.get(required)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{where} tester kind '{kind}' needs '{required}'")
    else:
        errors.append(f"{where} unknown tester kind '{kind}' (known kinds: {known})")

    prefix = f"{module_name}/"
    for path in sorted(_placeholders_in(raw)):
        if not path.startswith(prefix):
            errors.append(
                f"{where} tester references '{path}', which is not in this module — "
                f"a tester may only read its own module's config"
            )
            continue
        # `system_fields` is empty when system.json could not be read; that is
        # reported by its own block, and guessing here would double-report.
        if system_fields and path[len(prefix):] not in system_fields:
            errors.append(
                f"{where} tester references '{path[len(prefix):]}', which is not a "
                f"field in this system.json"
            )
    return errors


def _mail_template_errors(module_dir: Path, manifest: dict) -> list[str]:
    """``mail_templates`` of the declarations the loader reads, checked by the one reader and
    loader the send path uses (D6)."""
    from .access import account_mail

    provides = effective_declarations(module_dir, manifest)
    if "mail_templates" not in provides:
        return []
    found = account_mail.load(module_dir, provides)
    return [f"mail_templates: {found}"] if isinstance(found, str) else []


def _class_path_errors(module_dir: Path, label: str, class_path) -> list[str]:
    """Report a declared class path — wrong TYPE and unresolvable are different errors."""
    if not isinstance(class_path, str):
        return [f"{label} 'class' must be a string, got {type(class_path).__name__}"]
    if not _resolve_class_path(module_dir, class_path):
        return [f"{label} class '{class_path}' does not resolve to a .py file"]
    return []


def _plain(expr) -> bool:
    """An expression that runs no code: absent, a literal, or a bare name."""
    return expr is None or isinstance(expr, ast.Constant | ast.Name)


def _plain_def(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A def with no decorator whose defaults and annotations run no code (they run when the class body runs)."""
    args = node.args
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    return not node.decorator_list and all(_plain(d) for d in [*args.defaults, *args.kw_defaults]) \
        and all(_plain(a.annotation) for a in every if a is not None) and _plain(node.returns)


def _methods_of(cls: ast.ClassDef) -> tuple[set[str], bool]:
    """Member names of ``cls`` and whether this static view is complete (no import, no execution).

    Complete only for a class with NO explicit base, no keyword, no dunder method of its own (`__init__`, `__getattr__`,
    `__new__`, ... can bind members) and a body that passes a whitelist. Everything else defers to the runtime.
    """
    names: set[str] = set()
    complete = not cls.keywords and not cls.bases  # not even `object`: a module can rebind that name
    for n in cls.body:
        # A WHITELIST, the simplest one: a docstring, `pass`, a plain def, or `name = literal-or-name`.
        # Everything else (a call, a decorator, a lambda, a nested class, an attribute read, import, if/try/with/for,
        # del, ...) can run code or bind members in a way only the runtime sees, so it defers.
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and _plain_def(n):
            names.add(n.name)
            if n.name.startswith("__") and n.name.endswith("__"):
                complete = False
        elif isinstance(n, ast.Assign | ast.AnnAssign) and _plain(n.value) and n.value is not None \
                and all(isinstance(t, ast.Name) for t in (n.targets if isinstance(n, ast.Assign) else [n.target])) \
                and (isinstance(n, ast.Assign) or _plain(n.annotation)):
            names |= {t.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target])}  # `require = apply`
        elif isinstance(n, ast.Pass) or (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)):  # `pass`, a docstring
            continue
        else:
            complete = False
    return names, complete


def _binds(body: list[ast.stmt], name: str) -> bool:
    """Whether the top level of a module binds ``name`` in any way (class, def, assignment, import, nested in if/try)."""
    for node in body:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return True
        if isinstance(node, ast.Import | ast.ImportFrom) and any((a.asname or a.name.split(".")[0]) == name for a in node.names):
            return True
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.For | ast.With | ast.AsyncWith) and any(
                isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store) for n in ast.walk(node)):
            return True
        if isinstance(node, ast.If | ast.Try | ast.For | ast.While | ast.With):
            parts = [node.body, getattr(node, "orelse", []), getattr(node, "finalbody", [])]
            parts += [h.body for h in getattr(node, "handlers", [])]
            if any(_binds(part, name) for part in parts):
                return True
    return False


def _data_patch_errors(module_dir: Path, declared) -> list[str]:
    """A data patch class has the DataPatch methods (`apply`, `require`): setup:upgrade calls both.

    Static only (SEC-5): this runs on the operator host over `app/code`, so it never imports module code.
    A base class from another file cannot be proven here: the trusted backend checks it at `setup:upgrade`.
    """
    from .module_loader import patch_declarations

    patches, errors = patch_declarations(declared)
    errors = [f"data patches: {e}" for e in errors]
    for patch in patches:
        label = f"data_patch.json: {patch['name']}"
        found = _class_path_errors(module_dir, label, patch["class"])
        errors.extend(found)
        if found:
            continue
        module_path, class_name = patch["class"].rsplit(".", 1)
        try:
            tree = ast.parse((module_dir / (module_path.replace(".", "/") + ".py")).read_bytes())  # bytes: a coding line counts
        except (SyntaxError, ValueError, OSError) as exc:
            errors.append(f"{label} file cannot be parsed: {type(exc).__name__}: {exc}")
            continue
        cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
                    and not n.decorator_list), None)
        if cls is None:
            if not _binds(tree.body, class_name):
                errors.append(f"{label} class '{class_name}' is not defined in its file")
            continue  # an alias, an import or a decorated class: the trusted runtime checks it
        defined, complete = _methods_of(cls)
        if complete:
            errors.extend(f"{label} class has no {m}() method" for m in ("apply", "require") if m not in defined)
    return errors


def validate_module(module_dir: Path) -> list[str]:
    """Validate a module directory structure and manifests.

    Returns list of error messages (empty = valid).
    """
    errors, _ = _validate_module(module_dir)
    return errors


def _discovered_dirs() -> dict[str, Path]:
    from .bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from .module_discovery import module_dirs_by_name

    return dict(module_dirs_by_name(CORE_MODULES_DIR, USER_MODULES_DIR))


def _acl_checks(module_dir: Path, manifest: dict,
                dirs: dict[str, Path] | None) -> tuple[list[str], frozenset[str]]:
    """The module's ``acl.json`` errors, and the leaves its routes may name: its own, core,
    and those of each module in its ``sequence`` (``dirs``: name -> dir; default: discovery).

    A file that is not valid gives no leaves; its errors are the finding."""
    name = module_dir.name
    data = acl.read(module_dir)
    errors = ["acl.json: invalid JSON"] if data is None else acl.errors(name, data)
    sequence = manifest.get("sequence", [])
    sequence = [s for s in sequence if isinstance(s, str)] if isinstance(sequence, list) else []
    if dirs is None:
        dirs = _discovered_dirs()
    found = [(name, module_dir), *((s, dirs[s]) for s in sequence if s in dirs and s != name)]
    try:
        registry = acl.load(found)
    except acl.AclError:
        registry = acl.core()
    return errors, acl.route_ids(registry, name, sequence)


def _validate_module(module_dir: Path, dirs: dict[str, Path] | None = None) -> tuple[list[str], dict | None]:
    """Validate a module and return (errors, parsed_manifest).

    The manifest is returned for cross-validation in validate_all(),
    avoiding a second read of module.json.
    """
    errors: list[str] = []
    module_dir = Path(module_dir)

    # module.json
    manifest_path = module_dir / "module.json"
    if not manifest_path.is_file():
        errors.append("module.json not found")
        return errors, None

    try:
        manifest = json.loads(manifest_path.read_text())
    except json.JSONDecodeError as e:
        errors.append(f"module.json: invalid JSON — {e}")
        return errors, None

    if not isinstance(manifest, dict):
        errors.append("module.json: must be a JSON object")
        return errors, None

    for field in REQUIRED_MANIFEST_FIELDS:
        if field not in manifest:
            errors.append(f"module.json: missing required field '{field}'")

    # The name keys the module registry, the tool namespace and every config path. A
    # non-string one is unhashable in half of those places and silently wrong in the rest.
    if "name" in manifest and (
        not isinstance(manifest["name"], str) or not manifest["name"].strip()
    ):
        errors.append("module.json: 'name' must be a non-empty string")

    # Validate sequence
    sequence = manifest.get("sequence", [])
    if not isinstance(sequence, list):
        errors.append("module.json: 'sequence' must be an array")
    else:
        for entry in sequence:
            if not isinstance(entry, str):
                errors.append(f"module.json: sequence entries must be strings, got {type(entry).__name__}")

    # Validate tools
    tools = manifest.get("tools", [])
    if "dynamic_tools" in manifest and not isinstance(manifest["dynamic_tools"], bool):
        errors.append("module.json: 'dynamic_tools' must be true or false")

    if not isinstance(tools, list):
        errors.append("module.json: 'tools' must be an array")
    else:
        for i, tool in enumerate(tools):
            if not isinstance(tool, dict):
                errors.append(f"module.json: tools[{i}] must be an object")
                continue
            # 'toolset' is required so every tool declares its admin-UI group
            # explicitly (the Tools screen falls back to the module name at
            # runtime, but validation makes the grouping intentional).
            for tf in ("type", "name", "description", "toolset"):
                if tf not in tool:
                    errors.append(f"module.json: tools[{i}] missing '{tf}'")

            tool_name = str(tool.get("name", ""))
            if "__" in tool_name:
                errors.append(f"module.json: tools[{i}] name '{tool_name}' must not contain '__'")
            # `dict.get(<list>)` raises TypeError (unhashable), which aborts validation
            # instead of reporting the malformed manifest. Report, then look up safely.
            tool_type = tool.get("type")
            if "type" in tool and not isinstance(tool_type, str):
                errors.append(
                    f"module.json: tools[{i}] 'type' must be a string, got "
                    f"{type(tool_type).__name__}"
                )
                tool_type = None
            suffix = FULL_ACCESS_TOOL_NAME_SUFFIXES.get(tool_type)
            if suffix and not tool_name.endswith(suffix):
                errors.append(
                    f"module.json: tools[{i}] type '{tool_type}' grants full read/write, so its "
                    f"name '{tool_name}' must end in '{suffix}' — capability must be visible "
                    "in the tool name (enablement is keyed by name, so renaming forces fresh consent)"
                )
            elif not suffix:
                squatted = next((s for s in RESERVED_TOOL_NAME_SUFFIXES if tool_name.endswith(s)), None)
                if squatted:
                    errors.append(
                        f"module.json: tools[{i}] name '{tool_name}' ends in '{squatted}', which is "
                        f"reserved for full-access tool types ({', '.join(sorted(FULL_ACCESS_TOOL_NAME_SUFFIXES))}) "
                        f"— type '{tool_type}' must not use it, otherwise the tool could later be "
                        "escalated in place by editing only its type, keeping its is_enabled grant"
                    )

            if "requires" in tool:
                req = tool["requires"]
                if not isinstance(req, str) or not req:
                    errors.append(
                        f"module.json: tools[{i}] 'requires' must be a non-empty string naming a "
                        "tool declared in this module's tools[]"
                    )
                elif req == tool.get("name"):
                    errors.append(f"module.json: tools[{i}] 'requires' must not be self-referential")
                elif req not in _declared_tool_names(tools):
                    errors.append(
                        f"module.json: tools[{i}] 'requires' must name a tool declared in this "
                        f"module's tools[] (got '{req}')"
                    )

            if "labels" in tool:
                labels = tool["labels"]
                if (not isinstance(labels, list) or not all(isinstance(x, str) for x in labels)
                        or len(set(labels)) != len(labels) or not set(labels) <= BUILTIN_LABEL_KEYS):
                    errors.append(
                        f"module.json: tools[{i}] 'labels' must be a list of distinct label keys "
                        f"(known: {', '.join(sorted(BUILTIN_LABEL_KEYS))})"
                    )
            if "availability" in tool and tool["availability"] != "conditional":
                errors.append(
                    f"module.json: tools[{i}] 'availability' must be \"conditional\" "
                    f"(got {tool['availability']!r})"
                )

        # Same-module duplicates are locally detectable, so a scoped `module:validate <name>`
        # must catch them; validate_tool_namespace reports CROSS-module collisions only.
        # TBX-2: by the enablement identity, so `GW` and `gw` are one name.
        from .declared_tools import key_identity

        seen_names: set[str] = set()
        for i, tool in enumerate(tools):
            if not isinstance(tool, dict):
                continue
            tool_name = tool.get("name")
            if isinstance(tool_name, str) and tool_name:
                if key_identity(tool_name) in seen_names:
                    errors.append(
                        f"module.json: tools[{i}] name '{tool_name}' is declared twice in this "
                        "module — enablement is keyed by name, so the duplicate is the same switch"
                    )
                seen_names.add(key_identity(tool_name))

        # A cycle would make the toolbox gate deny every tool on it (enabledCheck fails closed),
        # while a naive display walk would report them unblocked. Reject it at the source instead
        # of asking both languages to agree on how to render an impossible manifest.
        edges = {
            str(t["name"]): t["requires"]
            for t in tools
            if isinstance(t, dict) and isinstance(t.get("name"), str)
            and isinstance(t.get("requires"), str) and t["requires"]
        }
        for start in sorted(edges):
            path = [start]
            seen = {start}
            current = edges.get(start)
            while current is not None:
                path.append(current)
                if current in seen:
                    errors.append(
                        "module.json: 'requires' cycle among tools: " + " -> ".join(path)
                    )
                    break
                seen.add(current)
                current = edges.get(current)

    declared_names = _declared_tool_names(tools) if isinstance(tools, list) else set()
    module_name = str(manifest.get("name") or module_dir.name)
    for tool_name, js_file in _literal_server_tool_names(module_dir).items():
        if tool_name in declared_names:
            continue
        errors.append(
            f"toolbox: tool '{tool_name}' is registered by {js_file} but not declared in "
            f"module.json tools[] — it is invisible in the admin Tools screen and in "
            f'tool:list; add {{"type": "mcp", "name": "{tool_name}", "description": "...", '
            f'"toolset": "{module_name}"}}'
        )

    # di.json
    di_path = module_dir / "di.json"
    if di_path.is_file():
        try:
            di = json.loads(di_path.read_text())
        except json.JSONDecodeError as e:
            errors.append(f"di.json: invalid JSON — {e}")
            di = None

        if di is not None and not isinstance(di, dict):
            errors.append("di.json: root must be an object")

        if isinstance(di, dict):
            if "agent_harnesses" in di:
                errors.extend(_validate_agent_harnesses(module_dir, di["agent_harnesses"]))
            for section in ("channels", "workflows", "commands", "upgrade_checks", "schedule_sources",
                            "dynamic_tool_gates"):
                if section not in di:
                    continue
                entries = di[section]
                # A section that is not an array is malformed, not empty: iterating a dict
                # would walk its KEYS and report nothing, and a scalar would raise TypeError.
                if not isinstance(entries, list):
                    errors.append(f"di.json: '{section}' must be an array")
                    continue
                for entry in entries:
                    if not isinstance(entry, dict) or "class" not in entry:
                        continue
                    errors.extend(
                        _class_path_errors(module_dir, f"di.json: {section}", entry["class"])
                    )
            if "regex_identity_types" in di:
                regex_types = di["regex_identity_types"]
                # Key presence (not `is not None`): an explicit `null` is a malformed declaration
                # and must be rejected as "not an array", not silently accepted.
                if not isinstance(regex_types, list):
                    errors.append("di.json: 'regex_identity_types' must be an array")
                else:
                    for i, t in enumerate(regex_types):
                        if not isinstance(t, str) or not _IDENTITY_TYPE_FORM.fullmatch(t):
                            errors.append(
                                f"di.json: regex_identity_types[{i}] must match ^[a-z][a-z0-9_]{{0,31}}$"
                            )

    # The declarations the loader actually loads — di.json OR module.json's `provides`, so
    # these run whether or not di.json exists. The SHAPE first: the readers mirror the lenient
    # loader, so a malformed declaration reads as an absent one and would else pass the gate.
    errors.extend(declaration_shape_errors(module_dir, manifest))
    errors.extend(_mail_template_errors(module_dir, manifest))
    errors.extend(validate_job_type_grammar(job_type_declarations(module_dir, manifest)))
    acl_errors, acl_ids = _acl_checks(module_dir, manifest, dirs)
    errors.extend(acl_errors)
    errors.extend(i18n.module_errors(module_dir, list((dirs if dirs is not None else _discovered_dirs()).values())))
    errors.extend(
        validate_route_grammar(module_dir.name, route_declarations(module_dir, manifest), acl_ids)
    )

    # events.json
    events_path = module_dir / "events.json"
    if events_path.is_file():
        try:
            events = json.loads(events_path.read_text())
        except json.JSONDecodeError as e:
            errors.append(f"events.json: invalid JSON — {e}")
            events = None

        if events is not None and isinstance(events, dict):
            # events.json format: {event_name: [observer_dicts]} or {"observers": [observer_dicts]}
            for _event_name, observer_list in events.items():
                if not isinstance(observer_list, list):
                    continue
                for observer in observer_list:
                    if not isinstance(observer, dict) or "class" not in observer:
                        continue
                    errors.extend(
                        _class_path_errors(module_dir, "events.json: observer", observer["class"])
                    )

    patch_path = module_dir / "data_patch.json"
    declared = None
    if patch_path.is_file():
        try:
            declared = json.loads(patch_path.read_text())
        except json.JSONDecodeError as e:
            errors.append(f"data_patch.json: invalid JSON — {e}")
    # The loader's rule: the file when it holds something, else the inline `data_patches` of module.json.
    from .module_loader import select_patch_declaration

    declared = select_patch_declaration(declared, manifest.get("data_patches"))
    if declared:
        errors.extend(_data_patch_errors(module_dir, declared))

    # config.json
    config_path = module_dir / "config.json"
    config = None
    if config_path.is_file():
        try:
            config = json.loads(config_path.read_text())
        except json.JSONDecodeError as e:
            errors.append(f"config.json: invalid JSON — {e}")
            config = None

        if isinstance(config, dict):
            # `tools/<name>/is_enabled` and `tools/<name>/sensitive` are merged across every
            # module by literal path, so a default here silently applies to whatever module owns
            # <name>. Require ownership.
            for key in config:
                m = _TOOL_DEFAULT_KEY.fullmatch(str(key))
                if m and m.group(1) not in declared_names:
                    errors.append(
                        f"config.json: '{key}' sets a default for a tool this module does not "
                        "declare in module.json tools[]"
                    )

    # Compat: an in-tree tool keeps its `tools/<name>/sensitive` default until the toolbox reads
    # labels only, so the two must say the same thing (ROADMAP: remove with the key).
    if isinstance(tools, list) and is_core_module(module_dir):
        own = config if isinstance(config, dict) else {}
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                continue
            labels = tool.get("labels")
            stub = isinstance(labels, list) and STUB_IN_TEST in labels
            if (str(own.get(f"tools/{tool['name']}/sensitive", "")) == "1") is not stub:
                errors.append(
                    f"module.json: tool '{tool['name']}' must carry the '{STUB_IN_TEST}' label exactly "
                    f"when config.json 'tools/{tool['name']}/sensitive' is \"1\""
                )

    errors.extend(validate_config_defaults(module_dir))

    # system.json
    system_path = module_dir / "system.json"
    if system_path.is_file():
        try:
            system = json.loads(system_path.read_text())
        except json.JSONDecodeError as e:
            errors.append(f"system.json: invalid JSON — {e}")
            system = None

        if system is not None and isinstance(system, dict):
            for field_name, field_def in system.items():
                if not isinstance(field_def, dict):
                    continue
                field_type = field_def.get("type")
                # A `not in` against a set raises TypeError on a list or a dict value, which
                # aborts validation instead of reporting the malformed manifest. Every
                # membership test on a manifest value checks the type first.
                # `if field_type` would skip every FALSY wrong type — `[]`, `{}`, `0`, `""`,
                # `false` all read as "absent" and pass. Only a genuinely absent key may pass.
                if field_type is not None and (
                    not isinstance(field_type, str) or field_type not in VALID_FIELD_TYPES
                ):
                    errors.append(
                        f"system.json: field '{field_name}' has invalid type {field_type!r}"
                    )
                native = field_def.get("native_config")
                if native is not None:
                    from .config_validation import NATIVE_CONFIG_FORMATS, mcp_servers_in
                    if not isinstance(native, str) or native not in NATIVE_CONFIG_FORMATS:
                        errors.append(
                            f"system.json: field '{field_name}' native_config must be json or toml"
                        )
                    elif mcp_servers_in(native, field_def.get("default", "")):
                        errors.append(
                            f"system.json: field '{field_name}' default defines MCP servers; "
                            f"a remote server is a connector"
                        )
                # `maxLength` is a NEW schema constraint the shared value validator
                # reads, so a typo must fail the manifest gate at setup:upgrade rather
                # than becoming a run-time TypeError inside that validator.
                if "maxLength" in field_def:
                    raw_max = field_def["maxLength"]
                    if isinstance(raw_max, bool) or not isinstance(raw_max, int):
                        errors.append(
                            f"system.json: field '{field_name}' maxLength must be a "
                            f"positive integer, got {raw_max!r}"
                        )
                    elif raw_max <= 0:
                        errors.append(
                            f"system.json: field '{field_name}' maxLength must be > 0, "
                            f"got {raw_max}"
                        )
                    if field_type is not None and field_type not in MAX_LENGTH_TYPES:
                        errors.append(
                            f"system.json: field '{field_name}' has 'maxLength' but type "
                            f"is '{field_type}' (only "
                            f"{'/'.join(sorted(MAX_LENGTH_TYPES))} support a length limit)"
                        )
                # Validate options for select/multiselect fields. A select supplies
                # EXACTLY ONE of literal `options` or a dynamic `options_source`
                # (harness lists are only known from di.json, not from system.json).
                is_select = field_type in ("select", "multiselect")
                has_options = "options" in field_def
                has_source = "options_source" in field_def
                if is_select and not has_options and not has_source:
                    errors.append(
                        f"system.json: field '{field_name}' (type '{field_type}') requires "
                        f"'options' or 'options_source'"
                    )
                if is_select and has_options and has_source:
                    errors.append(
                        f"system.json: field '{field_name}' declares both 'options' and "
                        f"'options_source' — exactly one is allowed"
                    )
                if has_source:
                    from .harness import SUPPORTED_SOURCES

                    if not is_select:
                        errors.append(
                            f"system.json: field '{field_name}' has 'options_source' but type "
                            f"is '{field_type}' (only select/multiselect support options)"
                        )
                    elif not isinstance(field_def["options_source"], str) or (
                        field_def["options_source"] not in SUPPORTED_SOURCES
                    ):
                        errors.append(
                            f"system.json: field '{field_name}' options_source "
                            f"{field_def['options_source']!r} is not supported "
                            f"(known: {', '.join(SUPPORTED_SOURCES)})"
                        )
                # The two security keys fail OPEN on a typo: `is_toolbox_only` compares
                # `access` with the exact string, and `env_allowed` refuses only the exact
                # boolean `false`. So `"toolbox-only"` or `"allowEnv": "false"` would deploy
                # with the boundary silently off. Reject them here, before any DB change.
                access = field_def.get("access")
                # `not in` on a list or a dict raises TypeError (unhashable), which aborts
                # validation instead of reporting it — the type check has to come first.
                if access is not None and (
                    not isinstance(access, str) or access not in VALID_ACCESS_VALUES
                ):
                    errors.append(
                        f"system.json: field '{field_name}' has invalid access {access!r} "
                        f"(known: {', '.join(sorted(VALID_ACCESS_VALUES))}) — a value the "
                        "resolver does not know leaves the field unrestricted"
                    )
                for flag in ("showInDefault", "showInWorkspace", "showInAgentView"):
                    if flag in field_def and not isinstance(field_def[flag], bool):
                        errors.append(
                            f"system.json: field '{field_name}' has non-boolean {flag} "
                            f"{field_def[flag]!r} — the scope gate reads it as truthy, so the "
                            "field stays editable at that scope"
                        )
                # A review fingerprint hashes the value into contract_hash: a secret has no
                # place there, and the Python side never reads a toolbox_only field (SEC-3).
                if "review_fingerprint" in field_def:
                    flag = field_def["review_fingerprint"]
                    if not isinstance(flag, bool):
                        errors.append(
                            f"system.json: field '{field_name}' has non-boolean review_fingerprint {flag!r}"
                        )
                    elif flag and (field_def.get("type") == "obscure" or field_def.get("access") == "toolbox_only"):
                        errors.append(
                            f"system.json: field '{field_name}' sets review_fingerprint on an obscure or "
                            "toolbox_only field"
                        )
                if "legacy_paths" in field_def:
                    errors.extend(_legacy_paths_errors(module_dir.name, field_name, field_def["legacy_paths"]))
                if "allowEnv" in field_def and not isinstance(field_def["allowEnv"], bool):
                    errors.append(
                        f"system.json: field '{field_name}' has non-boolean allowEnv "
                        f"{field_def['allowEnv']!r} — only `false` refuses the ENV source, so "
                        "any other type leaves the field settable from the environment"
                    )

                # A field that refused the ENV source cannot be supplied through the
                # environment. Catching it here means `setup:upgrade` aborts BEFORE any DB
                # change, instead of the deploy running with a value the resolver ignores.
                if field_def.get("allowEnv") is False:
                    # The SAME mapping the resolver uses (`-` -> `_`, `/` -> `__`), imported
                    # rather than restated: a validator that computes a different key than the
                    # resolver silently passes the variable it promised to reject (a hyphenated
                    # module, a slash-keyed field).
                    from .config_resolver import path_to_env_key

                    env_key = path_to_env_key(f"{module_name}/{field_name}")
                    if os.environ.get(env_key) is not None:
                        errors.append(
                            f"system.json: field '{field_name}' declares allowEnv:false but "
                            f"{env_key} is set — the resolver ignores it. Remove the variable "
                            f"and use `agento config:set {module_name}/{field_name} "
                            f"--scope workspace` (the value is read from stdin — never argv)."
                        )

                # `depends_on` is validated for EVERY field, not only those with an
                # options_source: a literal-options select can declare it too, and a
                # dangling dependency there silently narrows to nothing at runtime.
                depends_on = field_def.get("depends_on")
                if depends_on is not None:
                    dep_field = str(depends_on).split("/")[-1]
                    if dep_field not in system:
                        errors.append(
                            f"system.json: field '{field_name}' depends_on "
                            f"'{depends_on}' which is not a field in this system.json"
                        )
                # A `provider_option` no provider declares hides the field FOREVER, with
                # no error anywhere — exactly the "guard that cannot fire" shape. So the
                # name must be a non-empty string AND claimed by some provider on disk.
                provider_option = field_def.get("provider_option")
                if provider_option is not None:
                    if not isinstance(provider_option, str) or not provider_option.strip():
                        errors.append(
                            f"system.json: field '{field_name}' provider_option must be "
                            f"a non-empty string"
                        )
                    elif not _provider_option_is_declared(provider_option.strip()):
                        errors.append(
                            f"system.json: field '{field_name}' provider_option "
                            f"'{provider_option}' is declared by no provider of any "
                            f"installed harness — the field would never be shown"
                        )
                if "tester" in field_def:
                    errors.extend(_validate_field_tester(
                        module_dir, module_dir.name.replace("-", "_"),
                        field_name, field_def["tester"], set(system.keys()),
                    ))
                if has_options and not is_select:
                    errors.append(
                        f"system.json: field '{field_name}' has 'options' but type is '{field_type}' (only select/multiselect support options)"
                    )
                if has_options:
                    options = field_def["options"]
                    if not isinstance(options, list):
                        errors.append(
                            f"system.json: field '{field_name}' options must be an array"
                        )
                    else:
                        for i, opt in enumerate(options):
                            if not isinstance(opt, dict):
                                errors.append(
                                    f"system.json: field '{field_name}' options[{i}] must be an object"
                                )
                            elif "value" not in opt or "label" not in opt:
                                errors.append(
                                    f"system.json: field '{field_name}' options[{i}] must have 'value' and 'label'"
                                )

            # Tool fields are nested under `tools`, so the loop above never sees
            # them. `tester_for_field` returns None for a tool path, so a tester
            # declared there would be a silently dead button.
            tool_fields = system.get("tools")
            if isinstance(tool_fields, dict):
                for tool_name, tool_def in tool_fields.items():
                    if not isinstance(tool_def, dict):
                        continue
                    for tf_name, tf_def in tool_def.items():
                        if isinstance(tf_def, dict) and "tester" in tf_def:
                            errors.append(
                                f"system.json: tool field '{tool_name}/{tf_name}' declares a "
                                f"'tester'; tool fields are gated by is_enabled and are "
                                f"never tested"
                            )

    return errors, manifest


def validate_all(core_dir: Path, user_dir: Path) -> dict[str, list[str]]:
    """Validate every module the framework would actually load.

    Returns dict of {module_name: [errors]} for modules with errors. Includes cross-module
    sequence validation (unresolvable dependencies) and cross-module harness collisions.

    Uses the SAME discovery path as ``bootstrap`` and ``setup:upgrade`` — including PyPI
    extensions bind-mounted at ``/opt/agento-src/<ext>``. Scanning only core + ``app/code``
    here (as this did) let a container extension load and run while ``agento module:validate``
    and ``bin/test`` silently skipped its manifest.
    """
    from .module_discovery import module_dirs_by_name

    results: dict[str, list[str]] = {}
    all_modules: dict[str, dict] = {}  # name -> manifest

    candidates = module_dirs_by_name(core_dir, user_dir)
    for name, entry in candidates:
        errors, manifest = _validate_module(entry, dict(candidates))
        if errors:
            results[name] = errors
        if manifest is not None:
            # A malformed 'name' is already reported above. Keying on it here would raise
            # TypeError (unhashable) and abort the whole run before printing any of it.
            declared = manifest.get("name")
            all_modules[declared if isinstance(declared, str) and declared else name] = manifest

    for module_name, errs in validate_tool_namespace(
        (name, manifest.get("tools", [])) for name, manifest in all_modules.items()
    ).items():
        results.setdefault(module_name, []).extend(errs)

    for module_name, errs in validate_job_types(
        (name, job_type_declarations(entry, all_modules.get(name, {})))
        for name, entry in candidates
    ).items():
        results.setdefault(module_name, []).extend(errs)

    for module_name, errs in validate_execution_hooks(
        (name, execution_hook_declarations(entry, all_modules.get(name, {})))
        for name, entry in candidates
    ).items():
        results.setdefault(module_name, []).extend(errs)

    # Cross-validate sequence references
    available_names = set(all_modules.keys())
    for name, manifest in all_modules.items():
        sequence = manifest.get("sequence", [])
        if not isinstance(sequence, list):
            continue  # already reported per-module; iterating a dict/str here reports nonsense
        for dep in sequence:
            if not isinstance(dep, str):
                continue  # already reported per-module; `in` on an unhashable dep would raise
            if dep not in available_names:
                results.setdefault(name, []).append(
                    f"module.json: sequence dependency '{dep}' not found on disk"
                )

    # Cross-module harness uniqueness. Per-module validation cannot see a harness id,
    # credential scope or Docker ARG key claimed by a DIFFERENT module, and a duplicate
    # scope would silently make one harness serve another's credential pool.
    for module_name, error in _collision_errors(candidates):
        results.setdefault(module_name, []).append(error)

    # An ACL id is unique across the framework file and every module.
    for module_name, error in acl.duplicates(candidates):
        results.setdefault(module_name, []).append(error)

    return results


def cross_module_errors(manifests) -> list[tuple[str, str]]:
    """Cross-module harness collisions for an already-scanned module set.

    Takes manifests rather than directories so ``setup:upgrade`` and ``bootstrap`` check the
    EXACT set they are about to act on — including PyPI extensions mounted outside both the
    core and user directories.
    """
    return _collision_errors([(m.name, Path(m.path)) for m in manifests])


def _collision_errors(candidates: list[tuple[str, Path]]) -> list[tuple[str, str]]:
    """Shared collision detection over ``[(module_name, module_dir)]``."""
    from .harness.manifest import parse_harness_declarations

    owners: dict[str, dict[str, str]] = {"harness id": {}, "credential_scope": {},
                                         "sandbox_package.version_env_key": {}}
    errors: list[tuple[str, str]] = []

    for name, module_dir in candidates:
        try:
            decls = parse_harness_declarations(module_dir / "di.json", name)
        except ValueError:
            continue  # per-module validation already reported this
        for decl in decls:
            claims = [("harness id", str(decl.descriptor.id))]
            claims += [
                ("credential_scope", str(sc))
                for sc in decl.descriptor.credential_scopes()
            ]
            pkg = decl.descriptor.sandbox_package
            if pkg is not None:
                claims.append(("sandbox_package.version_env_key", pkg.version_env_key))
            for kind, value in claims:
                prior = owners[kind].get(value)
                if prior is not None and prior != name:
                    errors.append((
                        name,
                        f"di.json: {kind} {value!r} is already declared by module "
                        f"{prior!r} — it must be unique across all modules",
                    ))
                else:
                    owners[kind][value] = name

    return errors


def _provider_option_is_declared(option: str) -> bool:
    """Whether ANY provider of any INSTALLED harness declares this provider option.

    Installed, not enabled — deliberately. ``agent_view`` is a core module and always
    enabled, but the only provider claiming ``base_url`` lives in ``pi``. Checking enabled
    modules made ``module:validate`` fail on ``agent_view`` the moment someone disabled
    ``pi``, which breaks the rule that every module must be safely disableable (and would
    abort ``setup:upgrade`` before any DB change). It also blocked validating a
    not-yet-enabled extension that declares its own provider option.

    Runtime *visibility* still resolves against enabled modules only: an unresolvable
    provider leaves the field shown, which is the safe direction.

    Read off disk — ``module:validate`` runs without a ``bootstrap()``. Declarations are
    parsed per module dir rather than through ``enumerate_harness_declarations``, which
    raises on duplicate harness ids; across the INSTALLED set a duplicate is legitimate
    (a local module shadowing a PyPI one of the same name). An unreadable manifest means
    "cannot tell" — return True so a discovery failure never becomes a bogus error.
    """
    try:
        from .harness.manifest import parse_harness_declarations
        from .module_discovery import iter_module_dirs, resolve_module_root

        for module_dir in iter_module_dirs(resolve_module_root()):
            try:
                declarations = parse_harness_declarations(
                    module_dir / "di.json", module_dir.name
                )
            except Exception:
                continue
            for declaration in declarations:
                for provider in declaration.descriptor.providers:
                    if option in provider.provider_options:
                        return True
        return False
    except Exception:
        return True


def _validate_runtime_config_fields(decl: dict, i: int, module_dir: Path) -> list[str]:
    """Validate one declaration's ``runtime_config_fields`` against system.json.

    Static twin of the check in ``register_harness``: a malformed allow-list must
    fail ``module:validate`` (and therefore ``setup:upgrade``) BEFORE any DB change,
    not at bootstrap. Secrets are declared as ``{"type": "obscure"}`` — checking an
    ``obscure: true`` flag would never match and would fail open.
    """
    errors: list[str] = []
    fields = decl.get("runtime_config_fields", [])
    if not isinstance(fields, list):
        return [f"di.json: agent_harnesses[{i}] 'runtime_config_fields' must be an array"]
    if not fields:
        return []
    if any(not isinstance(f, str) or not f for f in fields):
        errors.append(
            f"di.json: agent_harnesses[{i}] 'runtime_config_fields' must contain "
            f"non-empty strings"
        )
        return errors
    if len(fields) != len(set(fields)):
        errors.append(
            f"di.json: agent_harnesses[{i}] 'runtime_config_fields' contains duplicates"
        )

    system_path = module_dir / "system.json"
    if not system_path.is_file():
        errors.append(
            f"di.json: agent_harnesses[{i}] declares runtime_config_fields but the module "
            f"has no system.json to declare them in"
        )
        return errors
    try:
        schema = json.loads(system_path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        errors.append(f"system.json: unreadable — {e}")
        return errors
    if not isinstance(schema, dict):
        errors.append("system.json: must be an object")
        return errors

    for fname in fields:
        fs = schema.get(fname)
        if fs is None:
            errors.append(
                f"di.json: runtime_config_fields names '{fname}', which system.json "
                f"does not declare"
            )
        elif not isinstance(fs, dict):
            errors.append(
                f"di.json: runtime_config_fields names '{fname}', but system.json declares "
                f"it as a {type(fs).__name__} rather than a schema object; cannot prove "
                f"it is not a secret"
            )
        elif fs.get("type") == "obscure":
            errors.append(
                f"di.json: runtime_config_fields names '{fname}', which is an 'obscure' "
                f"(secret) field; secrets must never reach command construction"
            )
    return errors


def _validate_agent_harnesses(module_dir: Path, decls) -> list[str]:
    """Statically validate ``agent_harnesses`` — before any DB change in setup:upgrade.

    Catches what would otherwise only surface at bootstrap (or worse, at INSERT time):
    an unresolvable adapter class, a default_provider that is not among the providers,
    duplicate ids/scopes/ARG keys, credential_required disagreeing with
    credential_scope/registration_modes, and a sandbox_package that would be unsafe or
    broken to render into a Dockerfile.
    """
    from .harness.descriptor import HarnessDescriptor

    errors: list[str] = []
    if not isinstance(decls, list):
        return ["di.json: 'agent_harnesses' must be an array"]

    seen_ids: set[str] = set()
    seen_scopes: set[str] = set()
    seen_env_keys: set[str] = set()
    for i, decl in enumerate(decls):
        if not isinstance(decl, dict):
            errors.append(f"di.json: agent_harnesses[{i}] must be an object")
            continue
        class_path = decl.get("class")
        if not isinstance(class_path, str) or not class_path:
            errors.append(f"di.json: agent_harnesses[{i}] is missing a 'class' path")
        elif not _resolve_class_path(module_dir, class_path):
            errors.append(
                f"di.json: agent_harnesses class '{class_path}' does not resolve to a .py file"
            )
        try:
            descriptor = HarnessDescriptor.from_declaration(decl)
        except ValueError as e:
            errors.append(f"di.json: agent_harnesses[{i}] — {e}")
            continue

        if descriptor.id in seen_ids:
            errors.append(f"di.json: duplicate harness id '{descriptor.id}'")
        seen_ids.add(str(descriptor.id))

        for scope in descriptor.credential_scopes():
            if scope in seen_scopes:
                errors.append(
                    f"di.json: duplicate credential_scope '{scope}' — one scope has "
                    f"exactly one owning declaration"
                )
            seen_scopes.add(str(scope))

        pkg = descriptor.sandbox_package
        if pkg is not None:
            if pkg.version_env_key in seen_env_keys:
                errors.append(
                    f"di.json: duplicate sandbox_package.version_env_key "
                    f"'{pkg.version_env_key}'"
                )
            seen_env_keys.add(pkg.version_env_key)

        errors.extend(_validate_runtime_config_fields(decl, i, module_dir))
    return errors
