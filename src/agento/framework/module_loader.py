"""Module loader — scans modules/*/module.json and imports declared classes."""

from __future__ import annotations

import importlib.util
import json
import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ModuleManifest:
    """Parsed module.json manifest."""

    name: str
    version: str
    description: str
    path: Path
    provides: dict[str, list[dict]] = field(default_factory=dict)
    tools: list[dict] = field(default_factory=list)
    log_servers: list[dict] = field(default_factory=list)
    config: dict[str, dict] = field(default_factory=dict)
    observers: dict[str, list[dict]] = field(default_factory=dict)  # events.json
    data_patches: dict = field(default_factory=dict)  # data_patch.json
    cron: dict = field(default_factory=dict)  # cron.json (cron job declarations)
    sequence: list[str] = field(default_factory=list)  # Magento-style: modules this depends on
    order: int = 1000  # Sort position within dependency tier
    dynamic_tools: bool = False  # opt in: `module_tool` rows add tools (declared_tools.py)


def select_patch_declaration(file_value, inline):
    """The data patch declaration of a module: ``data_patch.json`` when it holds something, else the inline
    ``data_patches`` of module.json, else ``{}``. The loader and ``module:validate`` both call this."""
    return file_value or inline or {}


def patch_declarations(declared) -> tuple[list[dict], list[str]]:
    """The data patch entries of a ``data_patch.json`` (or inline ``data_patches``) value, and its shape errors.

    ONE parser for the loader (``data_patch.get_all_pending``) and ``module:validate``: ``patches`` is a list
    of objects that each have a string ``name`` and a string ``class``.
    """
    if not isinstance(declared, dict):
        return [], ["data patches must be a JSON object with a 'patches' list"]
    patches = declared.get("patches", [])
    if not isinstance(patches, list):
        return [], ["'patches' must be a list"]
    good: list[dict] = []
    errors: list[str] = []
    for i, patch in enumerate(patches):
        if not isinstance(patch, dict) or not isinstance(patch.get("name"), str) or not isinstance(patch.get("class"), str):
            errors.append(f"patch #{i + 1} must be an object with a string 'name' and a string 'class'")
        else:
            good.append(patch)
    return good, errors


def _read_json(path: Path) -> dict | list | None:
    """Read a regular JSON file. Returns None if absent, malformed, or a pipe or a device."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def parse_module_dir(entry: Path) -> ModuleManifest | None:
    """Parse ONE module directory into a manifest, or None if it is not a module.

    The single parse: ``scan_modules`` and ``module_discovery.scan_all_modules`` both go
    through it, so the manifest a directory yields never depends on which caller found it.
    """
    if not entry.is_dir() or entry.name.startswith("_"):
        return None
    manifest_path = entry / "module.json"
    if not manifest_path.is_file():
        return None
    data = json.loads(manifest_path.read_text())

    # Magento-style: read companion JSON files for each concern.
    # Falls back to module.json inline sections for backward compatibility.
    return ModuleManifest(
        name=data.get("name", entry.name),
        version=data.get("version", "0.0.0"),
        description=data.get("description", ""),
        path=entry,
        provides=_read_json(entry / "di.json") or data.get("provides", {}),
        observers=_read_json(entry / "events.json") or data.get("observers", {}),
        tools=data.get("tools", []),
        log_servers=data.get("log_servers", []),
        config=_read_json(entry / "system.json") or data.get("config", {}),
        data_patches=select_patch_declaration(_read_json(entry / "data_patch.json"), data.get("data_patches")),
        cron=_read_json(entry / "cron.json") or data.get("cron", {}),
        sequence=data.get("sequence", []),
        order=data.get("order", 1000),
        dynamic_tools=data.get("dynamic_tools") is True,
    )


def scan_modules(modules_dir: str = "/modules") -> list[ModuleManifest]:
    """Scan ONE modules directory and return parsed manifests.

    Skips directories starting with ``_`` (e.g. ``_example``). Callers that need the whole
    module set (core + app/code + the container extension mount, with shadowing) use
    ``module_discovery.scan_all_modules`` instead.
    """
    base = Path(modules_dir)
    if not base.is_dir():
        return []
    return [m for m in (parse_module_dir(e) for e in sorted(base.iterdir())) if m is not None]


def _try_package_import(module_dir: Path, module_dotted: str, class_name: str) -> type | None:
    """Try to import via the normal Python package system.

    Works for core modules that are part of the ``agento`` package
    (e.g. ``src/agento/modules/jira/src/channel.py`` → ``agento.modules.jira.src.channel``).
    Returns None for user modules not on the Python path.
    """
    try:
        # Core modules live under agento.modules.<name>
        # Detect by checking if "modules" is a parent of module_dir
        parts = module_dir.parts
        try:
            # Find the last "modules" directory (avoids matching repo-level dirs)
            modules_idx = len(parts) - 1 - list(reversed(parts)).index("modules")
        except ValueError:
            return None
        # module_dir is e.g. .../src/agento/modules/jira → module name is parts[modules_idx+1]
        # Package path: agento.modules.<name>.<module_dotted>
        module_name = parts[modules_idx + 1]
        full_module = f"agento.modules.{module_name}.{module_dotted}"
        mod = importlib.import_module(full_module)
        return getattr(mod, class_name)
    except (ImportError, AttributeError, IndexError):
        return None


def is_confined_class_path(module_dir: Path, class_path: str) -> bool:
    """True when every segment is an identifier AND the file stays under the module.

    Both halves are needed. The identifier check rejects `src/t.T` and `src.t-2.T`
    before they reach the filesystem; the `relative_to` check is what stops
    `..src.t.T` and a symlink pointing out of the module — hence `resolve()` on
    both sides.
    """
    parts = class_path.split(".")
    if len(parts) < 2 or not all(part.isidentifier() for part in parts):
        return False
    try:
        target = (module_dir / (".".join(parts[:-1]).replace(".", "/") + ".py")).resolve()
        target.relative_to(module_dir.resolve())
    except (ValueError, OSError):
        return False
    return True


def import_class(module_dir: Path, class_path: str) -> type:
    """Import a class from a module directory.

    ``class_path`` is a dotted path like ``src.channel.JiraChannel``.
    The last segment is the class name; the rest map to a file path
    relative to *module_dir*.

    For core modules (part of the ``agento`` package), uses normal Python
    imports so the class identity is shared with test code. Falls back to
    ``spec_from_file_location`` for user modules in ``app/code/``.

    Example::

        import_class(Path("/modules/jira"), "src.channel.JiraChannel")
        # loads /modules/jira/src/channel.py and returns the JiraChannel class
    """
    if not is_confined_class_path(module_dir, class_path):
        raise ValueError(
            f"class_path must be a dotted path inside the module, got: {class_path!r}"
        )
    parts = class_path.rsplit(".", 1)
    module_dotted, class_name = parts

    # Convert dotted module path to file path
    rel_path = module_dotted.replace(".", os.sep) + ".py"
    file_path = module_dir / rel_path
    if not file_path.exists():
        raise FileNotFoundError(
            f"Module file not found: {file_path} (from class_path={class_path!r})"
        )

    # Try normal Python import first (core modules on the package path)
    cls = _try_package_import(module_dir, module_dotted, class_name)
    if cls is not None:
        return cls

    # Fallback: isolated import for user modules (app/code/)
    spec_name = f"agento_module.{module_dir.name}.{module_dotted}"
    spec = importlib.util.spec_from_file_location(spec_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create import spec for {file_path}")

    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    if not hasattr(mod, class_name):
        raise AttributeError(
            f"{file_path} does not define {class_name!r}"
        )
    return getattr(mod, class_name)
