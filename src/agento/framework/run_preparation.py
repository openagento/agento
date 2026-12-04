"""Shared pre-spawn pipeline for jobs (consumer) and interactive runs (``agento run``).

Encapsulates the freshness check + per-run artifacts dir + build copy that
both paths must do identically: claim the credential elsewhere, but
materialize the workspace the same way so a manual ``agento run`` lands in
the same dir layout the consumer prepares for a real job.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from .artifacts_dir import (
    SHARED_LINK,
    build_artifacts_dir,
    copy_build_to_artifacts_dir,
    deliver_attachments,
    get_current_build_dir,
    prepare_artifacts_dir,
    prepare_thread_dir,
)
from .event_manager import get_event_manager
from .events import WorkspaceBuildCheckEvent
from .persistent_home import (
    SessionFinder,
    copy_back_persistent_paths,
    copy_in_persistent_paths,
    drop_persistent_paths,
    ensure_state_dir,
    link_persistent_paths,
    session_relocations,
)
from .ssh_identity import (
    ResolvedSshIdentity,
    materialize_ssh_public_identity,
    resolve_ssh_identity,
    scrub_ssh_private_key,
)
from .workspace_paths import BUILD_DIR

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from .agent_manager.models import CredentialRecord
    from .agent_view_runtime import AgentViewRuntime


def _build_root_for_current_build(
    current_build: Path,
    workspace_code: str,
    agent_view_code: str,
) -> Path:
    for parent in current_build.parents:
        if parent.name == agent_view_code and parent.parent.name == workspace_code:
            return parent.parent.parent
    return Path(BUILD_DIR)


def state_root_for_codes(workspace_code: str, agent_view_code: str, persistent_paths: list[str]) -> Path:
    """The agent_view's ``state/`` dir, next to its current build (created when missing)."""
    current_build = get_current_build_dir(workspace_code, agent_view_code)
    build_root = (
        _build_root_for_current_build(current_build, workspace_code, agent_view_code)
        if current_build else Path(BUILD_DIR)
    )
    return ensure_state_dir(workspace_code, agent_view_code, persistent_paths, build_root=build_root)


def session_finder(harness: str | None) -> SessionFinder | None:
    """The harness adapter's optional ``session_file``, read with ``getattr`` (an adapter
    that predates it has none: its runs get the whole persistent store, as before)."""
    from .harness import find_harness
    entry = find_harness(harness) if harness else None
    return getattr(getattr(entry, "adapter", None), "session_file", None)


def _find_session(finder: SessionFinder, root: Path, session_id: str) -> Path | None:
    """``finder(root, session_id)``; a finder that raises finds nothing."""
    try:
        return finder(root, session_id)
    except Exception as exc:
        logger.debug("session_file failed for session %s: %s", session_id, type(exc).__name__)
        return None


def save_persistent_state(
    runtime: AgentViewRuntime,
    home_dir: Path | str | None,
    *,
    session_ids: Iterable[str | None] = (),
) -> None:
    """After a run: the persistent HOME paths it changed go back to the agent_view's
    ``state/`` (``copy_in_persistent_paths`` gave it a copy), a resumed session to the path
    it has there (``session_ids``: the sessions the run resumed or made). Once all is saved,
    the persistent paths leave the run dir. Call it only once the runner gave the HOME back
    to ``agent``."""
    if home_dir is None or not runtime.harness or runtime.agent_view is None or runtime.workspace is None:
        return
    from .harness import persistent_home_paths_for
    persistent_paths = persistent_home_paths_for(runtime.harness)
    if not persistent_paths:
        return
    home = Path(home_dir)
    state_root = state_root_for_codes(runtime.workspace.code, runtime.agent_view.code, persistent_paths)
    relocate = session_relocations(session_finder(runtime.harness), home, state_root, session_ids)
    conflicts = copy_back_persistent_paths(home, state_root, persistent_paths, relocate=relocate)
    if conflicts:
        logger.warning("Run HOME %s kept: state/ cannot take %s", home,
                       ", ".join(str(p.relative_to(home)) for p in conflicts))
        return
    drop_persistent_paths(home, persistent_paths)


def _ensure_private_ssh_dir(artifacts_dir: Path | str) -> None:
    """Make ``artifacts_dir/.ssh`` a REAL 0700 directory, never a symlink.

    ``copy_build_to_artifacts_dir`` symlinks every non-owned directory, so a build made
    before this change leaves the run's ``.ssh`` pointing back into the shared build dir —
    writing an identity through that link would recreate the exact bug this closes.
    """
    ssh_dir = Path(artifacts_dir) / ".ssh"
    if ssh_dir.is_symlink():
        ssh_dir.unlink()
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    ssh_dir.chmod(0o700)


def _build_serves(build_dir: Path, harness: str) -> bool:
    """Whether ``build_dir`` was made for ``harness``: it holds the harness's own files."""
    from .harness import owned_paths_for
    files, dirs = owned_paths_for(harness)
    owned = files | dirs
    return not owned or any((Path(build_dir) / p).exists() for p in owned)


def check_workspace_build(em, agent_view_id: int) -> None:
    """Dispatch ``workspace_build_check_before`` and re-raise ``event.error``."""
    check_event = WorkspaceBuildCheckEvent(agent_view_id=agent_view_id)
    em.dispatch("workspace_build_check_before", check_event)
    if check_event.error is not None:
        raise check_event.error


def _link_thread_and_deliver(thread_key: str | None, attachments: str | None,
                             artifacts_dir: Path) -> None:
    """Link the run's ``./shared`` and put the job's attachments where its prompt says.

    With a thread, the destination is the THREAD's own dir, never the run's ``./shared``
    link: every destination component is opened with ``O_NOFOLLOW``, and a link is exactly
    what that refuses (SEC-5). With no thread, ``./shared`` is a real dir of the run dir and
    is itself the destination - the panel always has a thread, so that is the fail-safe
    branch, not a feature: without it a job with attachments would run with the paths its
    own prompt names simply absent.
    """
    shared = Path(artifacts_dir) / SHARED_LINK
    if thread_key is not None:
        shared = prepare_thread_dir(thread_key, artifacts_dir) / SHARED_LINK
    if attachments:
        deliver_attachments(attachments, shared)


def materialize_run_workspace(
    runtime: AgentViewRuntime,
    *,
    run_id: int | str,
    agent_config_svc=None,
    toolbox_url: str = "http://toolbox:3001",
    em=None,
    credential: CredentialRecord | None = None,
    purge_credentials: bool = False,
    effective_model: str | None = None,
    capability_token: str | None = None,
    ssh_identity: ResolvedSshIdentity | None = None,
    check_build: Callable[[object, int], None] | None = None,
    link_state: bool = False,
    thread_key: str | None = None,
    attachments: str | None = None,
    resume_session_ids: Sequence[str] = (),
) -> tuple[Path | None, Path | None]:
    """Prepare ``(home_dir, working_dir)`` for one run.

    Dispatches ``workspace_build_check_before`` (re-raising ``event.error``),
    creates the per-run artifacts dir, copies the current build into it, and
    materializes the selected credential into the per-run HOME. With
    ``purge_credentials`` and no credential it instead REMOVES any credential state the
    copied build carried, so a credential-free interactive run really is credential-free.
    Falls back to a fresh ``WorkspaceAdapter.prepare_workspace`` when no build
    exists yet.

    ``ssh_identity`` is the run's already-resolved SSH identity (the spawn path resolves
    it once and also needs it for the env). Only the NON-SECRET parts are written; the
    private key is never a file. ``None`` resolves it here from ``agent_config_svc``.

    ``check_build(em, agent_view_id)`` replaces the plain check; the consumer passes one
    that remembers a passed check for one poll interval.

    ``run_id`` is the job id (``int``) for the consumer or a unique string for
    ``agento run``. An ``int`` id scopes the run to a job via
    ``inject_runtime_params``; a ``str`` id scopes it to the run itself, so the toolbox
    can still give it a desk of its own. Injection also runs when a per-run override has
    to reach the harness's config, and when the run carries a ``capability_token`` — the
    build itself carries no claims, so a run without one reaches the toolbox with none.
    Each is passed only to an adapter that names the keyword, so an adapter predating
    either keeps the build's baked config as-is.

    ``thread_key`` is the random key of the job's thread (``Job.thread_key``): the run dir
    gets ``./shared``, a link to the thread's ``shared/`` dir (``prepare_thread_dir``).

    ``attachments`` is the job's descriptor of files the run must find under
    ``./shared/attachments/`` (``artifacts_dir.deliver_attachments``). A job with no thread
    gets them under its own run dir's ``shared/`` — the fail-safe branch, not a feature.
    ``agento run`` has no job, so no thread and no link.

    ``resume_session_ids`` are the sessions the run may resume: only they are copied from
    the agent_view's ``state/`` into the run HOME (``copy_in_persistent_paths``).

    Returns ``(None, None)`` when ``runtime`` carries no agent_view/workspace
    (blank jobs), mirroring the consumer guard.
    """
    if runtime.agent_view is None or runtime.workspace is None:
        return None, None

    agent_view_id = runtime.agent_view.id
    (check_build or check_workspace_build)(em or get_event_manager(), agent_view_id)

    artifacts_dir = build_artifacts_dir(
        runtime.workspace.code, runtime.agent_view.code, run_id,
    )
    prepare_artifacts_dir(artifacts_dir)

    current_build = get_current_build_dir(
        runtime.workspace.code, runtime.agent_view.code,
    )
    # The per-run model: an explicit override (`--model`) wins over the agent_view's
    # configured value. Resolved for BOTH branches — while this lived inside the
    # `current_build` branch the no-build fallback never saw an override at all.
    effective_model = effective_model or getattr(runtime, "model", None)

    def prepare_fresh() -> None:
        """Materialize the harness's own files with no build to copy them from."""
        from .harness import (
            get_agent_config,
            get_harness,
            get_harness_config,
            supply_harness_config,
            workspace_adapter_for,
        )
        agent_config = get_agent_config(agent_config_svc) if agent_config_svc else {}
        # The adapter materializes FROM this config, so the run's effective runtime has to
        # be in it: a `--model` override, or a job pinned to another harness than the
        # view's (whose configured provider/model describe the view's harness, not this
        # one) would otherwise bake the wrong expectation and fail the run's own guard.
        agent_config = {
            **agent_config,
            **{k: v for k, v in (
                ("harness", runtime.harness),
                ("provider", getattr(runtime, "provider", None)),
                ("model", effective_model),
            ) if v},
        }
        writer = workspace_adapter_for(runtime.harness)
        # The harness's own allow-listed config too, or settings that depend on it are
        # silently ignored on this path only.
        harness_config = (
            get_harness_config(agent_config_svc, get_harness(runtime.harness))
            if agent_config_svc is not None else {}
        )
        kwargs = supply_harness_config(
            writer,
            {"agent_view_id": agent_view_id, "toolbox_url": toolbox_url},
            harness_config,
        )
        writer.prepare_workspace(artifacts_dir, agent_config, **kwargs)

    state_build_root: Path | None = None
    if current_build is not None:
        if runtime.harness and not _build_serves(current_build, runtime.harness):
            # The build is made for the view's harness. A job pinned to another one gets
            # its own files fresh; the copy below then injects into them and leaves the
            # view harness's files (its credential among them) out of this run.
            prepare_fresh()
        # int job ids scope the run to a job; a str run id (`agento run`) has no job
        # scope, so it scopes by its own run id instead — the same unique segment this
        # run's artifacts dir already ends with — and still needs the override applied.
        inject_id = run_id if isinstance(run_id, int) else None
        inject_run = run_id if isinstance(run_id, str) else None
        copy_build_to_artifacts_dir(
            current_build, artifacts_dir,
            job_id=inject_id,
            run_id=inject_run,
            capability_token=capability_token,
            toolbox_url=toolbox_url,
            harness=runtime.harness,
            effective_model=effective_model,
            effective_provider=getattr(runtime, "provider", None),
        )
        state_build_root = _build_root_for_current_build(
            current_build,
            runtime.workspace.code,
            runtime.agent_view.code,
        )
    elif runtime.harness:
        from .harness import workspace_adapter_for
        prepare_fresh()
        if capability_token is not None:
            # The build-copy path injects via copy_build_to_artifacts_dir; a
            # freshly-prepared workspace must get the same treatment or the run
            # would reach the toolbox with no capability at all.
            workspace_adapter_for(runtime.harness).inject_runtime_params(
                artifacts_dir,
                job_id=run_id if isinstance(run_id, int) else None,
                run_id=run_id if isinstance(run_id, str) else None,
                capability_token=capability_token,
                toolbox_url=toolbox_url,
            )

    # After the build copy: the link wins over an entry the build named `shared`.
    _link_thread_and_deliver(thread_key, attachments, artifacts_dir)

    # SSH identity: the NON-SECRET files only. The private key is never written — it is
    # delivered in memory through the per-run env to a per-run ssh-agent (ssh_prelude.py).
    # `ssh_identity` is passed by both spawn paths so the four config values are read ONCE
    # per run; the `None` default resolves here so existing callers stay valid.
    if not Path(artifacts_dir).is_dir():
        # Nothing to scrub and nowhere to write. `prepare_artifacts_dir` above guarantees
        # the dir in production, so this only fires when a caller stubbed it out.
        logger.debug("Run dir %s absent — skipping SSH identity", artifacts_dir)
    else:
        # UNCONDITIONAL, and before anything that depends on config: a build made BEFORE
        # this change can still carry .ssh/id_rsa, which the copy above brought along.
        # Whether this run gets an identity is irrelevant to whether it may read an old
        # key, so neither step may sit behind the config service. Fails closed: a key we
        # cannot remove is a key the agent can read, so the run must not start.
        _ensure_private_ssh_dir(artifacts_dir)
        scrub_ssh_private_key(artifacts_dir)
        if agent_config_svc is None and ssh_identity is None:
            logger.warning(
                "No agent_view config service for this run — it gets no SSH identity, so "
                "git-over-SSH will not authenticate",
            )
        else:
            resolved = (
                ssh_identity if ssh_identity is not None
                else resolve_ssh_identity(agent_config_svc)
            )
            materialize_ssh_public_identity(artifacts_dir, resolved)

    if runtime.harness:
        from .harness import persistent_home_paths_for, refuse_direct_mcp_servers, workspace_adapter_for
        persistent_paths = persistent_home_paths_for(runtime.harness)
        if persistent_paths:
            state_root = ensure_state_dir(
                runtime.workspace.code,
                runtime.agent_view.code,
                persistent_paths,
                build_root=state_build_root or BUILD_DIR,
            )
            # A run uid never gets state/, so it gets a copy (`save_persistent_state`). Only a
            # run that is `agent`'s own (`agento run`) may link to it.
            if link_state:
                link_persistent_paths(artifacts_dir, state_root, persistent_paths)
            else:
                finder = session_finder(runtime.harness)
                sessions = None if finder is None else [
                    p for sid in resume_session_ids
                    if (p := _find_session(finder, state_root, sid)) is not None
                ]
                copy_in_persistent_paths(artifacts_dir, state_root, persistent_paths,
                                         sessions=sessions)

        if credential is not None:
            writer = workspace_adapter_for(runtime.harness)
            writer.write_credentials(artifacts_dir, credential)
        elif purge_credentials:
            # The run dir was COPIED from the current build, which may already hold
            # credentials a previous `materialize_agent_credentials` wrote. A deliberately
            # credential-free interactive run must not inherit them: they could belong to a
            # credential that is now disabled, errored or deregistered.
            writer = workspace_adapter_for(runtime.harness)
            writer.remove_credentials(artifacts_dir)

        # The last step, over the files the run will use: a direct MCP server bypasses the
        # toolbox, so the run does not start (SEC-9). Job and interactive run share this one place.
        refuse_direct_mcp_servers(workspace_adapter_for(runtime.harness), runtime.harness, artifacts_dir, toolbox_url)

    return artifacts_dir, artifacts_dir
