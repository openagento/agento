"""Harness contract — the plugin boundary for agent-driving programs.

Three independent axes: **harness** (the program driving the agent), **provider**
(the model/API vendor) and **model**. A new harness registers itself through
``agent_harnesses`` in its own ``di.json``; nothing in ``src/agento/framework/``
needs to change.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from .descriptor import (
    CredentialRegistrationMode,
    CredentialScope,
    HarnessCapabilities,
    HarnessDescriptor,
    HarnessId,
    ModelProviderDescriptor,
    ProviderId,
    SandboxPackage,
)
from .harness_options import (
    HARNESS_OPTION_KEY,
    is_harness_option_hidden,
    modules_declaring,
)
from .manifest import (
    HarnessDeclaration,
    enumerate_harness_declarations,
    enumerate_sandbox_packages,
    parse_harness_declarations,
)
from .options_source import SUPPORTED_SOURCES, resolve_options
from .protocols import (
    AGENT_CONFIG_PREFIX,
    AgentHarnessAdapter,
    AuthResult,
    CommandBuilder,
    CredentialAuthenticator,
    CredentialLimits,
    InteractiveLogin,
    LimitWindow,
    LoginPrompt,
    ParseSummary,
    Runner,
    StreamRenderer,
    ToolUse,
    TranscriptReader,
    UnsupportedRegistrationMode,
    WorkspaceAdapter,
    get_agent_config,
    get_harness_config,
    supply_harness_config,
)
from .provider_options import (
    PROVIDER_OPTION_KEY,
    is_provider_option_hidden,
    provider_option_names,
)
from .registry import (
    DuplicateCredentialScopeError,
    DuplicateHarnessError,
    ObscureRuntimeConfigError,
    RegisteredHarness,
    UnknownHarnessError,
    account_label_for_scope,
    clear,
    create_runner,
    find_harness,
    get_authenticator,
    get_harness,
    get_harness_for_scope,
    list_credential_scopes,
    list_descriptors,
    list_harnesses,
    owned_paths_for,
    persistent_home_paths_for,
    register_harness,
    resolve_credential_scope,
    resolve_provider,
    workspace_adapter_for,
)
from .runtime import (
    HarnessRunContext,
    McpInitReport,
    McpServerStatus,
    RunRequest,
    RunResult,
    ToolboxConnectionSpec,
)
from .subprocess_runner import SESSION_ID, SubprocessRunner, harness_base_env, move_session_into

_MCP_PATHS = ("/mcp", "/sse")


def toolbox_origin(url: str) -> tuple[str, str, int]:
    """Parse a trusted toolbox URL into a comparable origin, or raise.

    Raising (rather than returning None) is the whole point: a sentinel return value
    compares equal to another sentinel, so a malformed toolbox_url would match every
    malformed server entry and inject the capability into all of them.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"toolbox_url is not a usable http(s) origin: {url!r}")
    return (
        parts.scheme,
        parts.hostname.lower(),
        parts.port or (443 if parts.scheme == "https" else 80),
    )


def is_toolbox_endpoint(url: str, target: tuple[str, str, int]) -> bool:
    """True only for OUR toolbox's MCP endpoint. Any parse failure is False."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        origin = (
            parts.scheme,
            parts.hostname.lower(),
            parts.port or (443 if parts.scheme == "https" else 80),
        )
    except ValueError:
        return False
    return origin == target and parts.path.rstrip("/") in _MCP_PATHS


class DirectMcpServerRefused(RuntimeError):
    """The run's config holds an MCP server that is not the toolbox, or the harness cannot prove it holds none."""


def detect_direct_mcp_servers(adapter: object, artifacts_dir: Path, toolbox_url: str) -> list[str] | None:
    """The run's MCP servers that bypass the toolbox, or ``None`` when that is unknown."""
    try:
        # Optional WorkspaceAdapter member (CODE-3): an adapter without it, or one that
        # fails to read its config, reports "unknown", never "none".
        names = adapter.direct_mcp_servers(artifacts_dir, toolbox_origin(toolbox_url))  # type: ignore[attr-defined]
    except Exception:
        return None
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        return None
    return names


def refuse_direct_mcp_servers(adapter: object, harness: str, artifacts_dir: Path, toolbox_url: str) -> None:
    """Refuse a run whose written config is not toolbox-only (SEC-9). An unknown result refuses too:
    the adapter contract is "prove that the effective launch config is toolbox-only". The message
    holds server names only, never a URL or a value."""
    direct = detect_direct_mcp_servers(adapter, artifacts_dir, toolbox_url)
    if direct is None:
        raise DirectMcpServerRefused(f"direct MCP check missing: {harness}")
    if direct:
        raise DirectMcpServerRefused(f"direct MCP server refused: {', '.join(sorted(direct))}")


__all__ = [
    "AGENT_CONFIG_PREFIX",
    "HARNESS_OPTION_KEY",
    "PROVIDER_OPTION_KEY",
    "SESSION_ID",
    "SUPPORTED_SOURCES",
    "AgentHarnessAdapter",
    "AuthResult",
    "CommandBuilder",
    "CredentialAuthenticator",
    "CredentialLimits",
    "CredentialRegistrationMode",
    "CredentialScope",
    "DirectMcpServerRefused",
    "DuplicateCredentialScopeError",
    "DuplicateHarnessError",
    "HarnessCapabilities",
    "HarnessDeclaration",
    "HarnessDescriptor",
    "HarnessId",
    "HarnessRunContext",
    "InteractiveLogin",
    "LimitWindow",
    "LoginPrompt",
    "McpInitReport",
    "McpServerStatus",
    "ModelProviderDescriptor",
    "ObscureRuntimeConfigError",
    "ParseSummary",
    "ProviderId",
    "RegisteredHarness",
    "RunRequest",
    "RunResult",
    "Runner",
    "SandboxPackage",
    "StreamRenderer",
    "SubprocessRunner",
    "ToolUse",
    "ToolboxConnectionSpec",
    "TranscriptReader",
    "UnknownHarnessError",
    "UnsupportedRegistrationMode",
    "WorkspaceAdapter",
    "account_label_for_scope",
    "clear",
    "create_runner",
    "detect_direct_mcp_servers",
    "enumerate_harness_declarations",
    "enumerate_sandbox_packages",
    "find_harness",
    "get_agent_config",
    "get_authenticator",
    "get_harness",
    "get_harness_config",
    "get_harness_for_scope",
    "harness_base_env",
    "is_harness_option_hidden",
    "is_provider_option_hidden",
    "is_toolbox_endpoint",
    "list_credential_scopes",
    "list_descriptors",
    "list_harnesses",
    "modules_declaring",
    "move_session_into",
    "owned_paths_for",
    "parse_harness_declarations",
    "persistent_home_paths_for",
    "provider_option_names",
    "refuse_direct_mcp_servers",
    "register_harness",
    "resolve_credential_scope",
    "resolve_options",
    "resolve_provider",
    "supply_harness_config",
    "toolbox_origin",
    "workspace_adapter_for",
]
