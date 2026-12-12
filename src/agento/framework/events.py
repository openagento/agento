"""Event data classes — mutable payloads for the event-observer system."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

from .job_models import Job, JobRequester

# --- Consumer lifecycle events ---


@dataclass
class ConsumerStartedEvent:
    """Dispatched when the consumer main loop begins."""


@dataclass
class ConsumerStoppingEvent:
    """Dispatched when the consumer begins graceful shutdown."""


@dataclass
class ConsumerReloadedEvent:
    """Dispatched after consumer hot-reload re-bootstrap succeeds."""

    module_count: int
    elapsed_ms: int


# --- Job lifecycle events ---


@dataclass
class JobClaimedEvent:
    """Dispatched after a job is dequeued and claimed (status → RUNNING)."""

    job: Job


@dataclass
class JobSucceededEvent:
    """Dispatched after a job completes successfully (status → SUCCESS)."""

    job: Job
    summary: str | None = None
    agent_type: str | None = None
    model: str | None = None
    elapsed_ms: int = 0


@dataclass
class JobFailedEvent:
    """Dispatched on any job failure (before retry/dead decision)."""

    job: Job
    error: Exception
    elapsed_ms: int = 0


@dataclass
class JobRetryingEvent:
    """Dispatched when a failed job is scheduled for retry (status → TODO)."""

    job: Job
    error: Exception
    delay_seconds: int = 0
    elapsed_ms: int = 0


@dataclass
class JobDeadEvent:
    """Dispatched when a failed job exhausts retries (status → DEAD)."""

    job: Job
    error: Exception
    elapsed_ms: int = 0


@dataclass
class JobBlockedEvent:
    """Dispatched when a job is halted by a *blocked* verification verdict
    (status → FAILED) — a deterministic configuration/infrastructure fault
    (e.g. a missing MCP credential) that will not heal on retry. Distinct from
    ``JobDeadEvent`` on purpose: the cause is the deployment, not the agent, so
    ops gets an actionable alert instead of a dead-letter that reads as an agent
    failure. The terminal status reuses the otherwise-unused ``FAILED`` member
    (``DEAD`` stays reserved for "the agent exhausted its retries").
    ``error`` is the ``JobVerificationFailed`` carrying the verdict."""

    job: Job
    error: Exception
    elapsed_ms: int = 0


class VerifyReason(StrEnum):
    """Canonical core reasons for a verification veto on a successful-looking job.

    Modules that veto for a domain-specific reason may define their own
    ``StrEnum`` and set it as ``Verdict.reason`` — see the annotation there.
    """

    NO_MCP_CALLS = "no_mcp_calls"
    TRANSCRIPT_MISSING = "transcript_missing"
    TRANSCRIPT_PARSE_FAILED = "transcript_parse_failed"
    MISCONFIGURED = "misconfigured"


@dataclass
class Verdict:
    """Verification verdict produced by ``job_finalize_before`` observers.

    Observers set this on the dispatched ``JobFinalizeEvent`` to veto a
    superficially successful job (rc=0) when channel-agnostic invariants
    are violated (e.g. the agent made zero ``mcp__toolbox__*`` tool calls).

    ``reason`` accepts any ``StrEnum``: ``VerifyReason`` is the canonical set of
    core reasons, but a module vetoing for a domain-specific reason may supply
    its own ``StrEnum`` member instead of misclassifying the veto as a core one.
    Consumers only read ``reason.value`` (the string), so any ``StrEnum`` works.

    ``blocked`` marks a deterministic configuration/infrastructure fault the
    world state cannot heal between attempts — a missing MCP credential, a
    broken tool config. It overrides ``retryable``: the retry policy stops
    after the first attempt (no wasted LLM re-runs) and the consumer routes
    the job to the ``FAILED`` terminal status with an admin alert instead of
    retrying it three times and dead-lettering it (``DEAD``) with a message
    that blames the agent.
    """

    retryable: bool
    reason: VerifyReason | StrEnum
    fresh_start: bool = False
    detail: str | None = None
    blocked: bool = False


@dataclass
class JobFinalizeEvent:
    """Dispatched after rc=0 (before the SUCCESS UPDATE) and again after
    finalization commits, regardless of outcome.

    Observers on ``job_finalize_before`` may mutate ``verdict`` to veto a
    success — the consumer then treats the run as a failure
    (``JobVerificationFailed``) and routes it through the normal retry/dead
    path. ``job_finalize_after`` carries the same event so downstream
    observers can read the final verdict (``None`` if the job committed as
    SUCCESS, otherwise the populated ``Verdict``).

    ``harness`` is the id of the program that drove this job (e.g. ``"claude"``,
    ``"codex"``), taken from the run result.
    """

    job: Job
    job_result: Any = None  # _JobResult — Any avoids circular import with consumer
    elapsed_ms: int = 0
    harness: str | None = None
    verdict: Verdict | None = None


class JobVerificationFailed(Exception):
    """Raised internally by the consumer when a ``job_finalize_before``
    observer sets a non-None ``Verdict`` on the event. Carries the verdict
    so the retry policy can honor ``verdict.retryable``."""

    def __init__(self, verdict: Verdict) -> None:
        super().__init__(f"job verification veto: {verdict.reason.value}")
        self.verdict = verdict


@dataclass
class JobPausedEvent:
    """Dispatched after a job is paused (status → PAUSED)."""

    job: Job


@dataclass
class JobResumedEvent:
    """Dispatched after a paused job is re-queued (status → TODO)."""

    job: Job


@dataclass
class JobPublishedEvent:
    """Dispatched after a new job is inserted into the queue."""

    type: str  # AgentType value
    source: str
    reference_id: str | None = None
    idempotency_key: str = ""
    agent_view_id: int | None = None
    priority: int = 50
    requester: JobRequester | None = None
    job_id: int | None = None  # set by publish_service; None from publisher.publish()


class ClaimVerdict(Enum):
    """What `job_claim_before` observers decided about one claim (PRD E3-E5 §4.4)."""

    ALLOW = "allow"
    DEFER = "defer"


@dataclass
class JobClaimBeforeEvent:
    """Dispatched inside the claim transaction, BEFORE the row goes RUNNING.

    An observer may set `verdict = DEFER` to send the job back to the queue untouched -
    same attempt count, no RUNNING row, no execution. `delay_ms` is how long the module
    wants it held; the framework clamps it, because a 0 would leave the row immediately
    eligible and restore the starvation the deferral exists to remove.

    This is the one dispatch in the framework that is **not fail-open**: an observer that
    raises defers the job. A claim is a decision about ordering, and an ordering rule that
    silently stops applying when its observer breaks is worse than a delayed job.

    An observer may set `detach_thread = True` to take the job out of its thread: before
    the line rules run, the framework moves it to its own default thread (`default_ref`)
    and clears its session (framework/threads.py `place_claim`). The move is permanent, also
    when the claim defers. A job already in its default thread stays there and continues
    the earlier turns of that thread. For a module that gates thread context by config.
    Checked on every claim.

    An observer may set `fresh_session = True` to start this turn with no earlier session:
    the job stays in its thread and line (the same order, the same shared directory), but
    the claim gives it no resume target and the deprecated `resume_session_resolver` is not
    asked. A retry still resumes its own crashed attempt. For a module that makes session
    continuity a config choice. Checked on every claim.
    """

    job_id: int
    verdict: ClaimVerdict = ClaimVerdict.ALLOW
    delay_ms: int | None = None
    detach_thread: bool = False
    fresh_session: bool = False


@dataclass
class JobDeferAfterEvent:
    """One unbroken run of deferrals, announced when it ENDS - never per deferral."""

    job_id: int
    stretch_seq: int
    defer_count: int
    reason: str = ""


@dataclass
class ExecutionEvent:
    """One attempt, starting, finishing or abandoned (PRD E3-E5 §5.3).

    The payload is deliberately three ids and nothing else: an observer that needs the
    outcome reads the module's own row, and an event that carried the error would put agent
    output and exception text in front of every observer of every run (SEC-6).
    """

    execution_id: str | None
    job_id: int
    attempt: int


# --- Conversation lifecycle events (PRD E3-E5 §6.4) ---
#
# Ids only, never content. A thread's title is user text and a message is user text; an
# event carrying either would put raw external input in front of every observer of every
# thread (EVT-3, SEC-6). An observer that needs the text reads the row it is told about.
#
# Nothing in-tree observes these, and that is not a reason to delete them (EVT-7): an event
# that marks a state change is the seam `app/code` and E7 extend. The durable writes are
# elsewhere - the `conversation_event` row and the outbox - so losing one of these
# notifications degrades a reaction, never the thread.


@dataclass
class ConversationCreatedEvent:
    """A new thread."""

    conversation_id: int
    agent_view_id: int | None
    user_id: int


@dataclass
class ConversationMessageEvent:
    """A user turn accepted and published."""

    conversation_id: int
    message_id: int
    job_id: int


@dataclass
class ConversationArchivedEvent:
    """A thread archived. ONE event for both paths - the owner archiving it by hand and
    §10.1 retiring it for idleness - because both go through one service function.
    `actor_id` is None exactly when no human did it."""

    conversation_id: int
    actor_id: int | None
    reason: str  # 'manual' | 'idle'


@dataclass
class ConversationReactivatedEvent:
    """An archived thread brought back."""

    conversation_id: int
    actor_id: int


@dataclass
class ConversationDeletedEvent:
    """A thread deleted, dispatched AFTER the delete commits. Notification only: the row and
    everything cascading from it are already gone, so an observer has nothing to read and
    nothing it does can affect the outcome."""

    conversation_id: int


@dataclass
class ArtifactDeleteAfterEvent:
    """A versioned artifact deleted from the panel (D-MINIAPP-2), dispatched after the store and
    the ``versioned_artifact`` row are gone. Hygiene only: no security check depends on an
    observer (a launch checks the pinned content)."""

    artifact_code: str


@dataclass
class ConversationUnblockedEvent:
    """An operator released a thread blocked on a paused turn (PRD E3-E5 §4.5)."""

    conversation_id: int
    message_id: int
    actor_id: int


# --- Worker pool lifecycle events (Phase 9.5) ---


@dataclass
class WorkerStartedEvent:
    """Dispatched when a worker slot begins processing a job."""

    worker_slot: str
    job_id: int


@dataclass
class WorkerStoppedEvent:
    """Dispatched when a worker slot finishes processing a job."""

    worker_slot: str
    job_id: int
    elapsed_ms: int = 0


@dataclass
class AgentViewRunStartedEvent:
    """Dispatched before agent CLI execution for a job with agent_view context."""

    job: Job
    agent_view_id: int | None = None
    harness: str | None = None
    provider: str | None = None
    model: str | None = None
    priority: int = 50
    artifacts_dir: str = ""


@dataclass
class AgentViewRunFinishedEvent:
    """Dispatched after agent CLI execution completes (success or failure)."""

    job: Job
    agent_view_id: int | None = None
    harness: str | None = None
    provider: str | None = None
    model: str | None = None
    elapsed_ms: int = 0
    success: bool = True


# --- Module lifecycle events ---


@dataclass
class ModuleLoadedEvent:
    """Dispatched after a module's capabilities are registered."""

    name: str
    path: Path


@dataclass
class ModuleRegisterEvent:
    """Dispatched when a module is first loaded (before capability registration)."""

    name: str
    path: Path
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModuleReadyEvent:
    """Dispatched after all modules are loaded (safe to query registries)."""

    name: str
    path: Path


@dataclass
class ModuleShutdownEvent:
    """Dispatched during graceful shutdown (reverse dependency order)."""

    name: str
    path: Path


@dataclass
class ModuleReloadEvent:
    """Dispatched on per-tick consumer hot-reload (reverse dependency order)."""

    name: str
    path: Path


# --- Config & setup lifecycle events ---


@dataclass
class ConfigSavedEvent:
    """Dispatched after a config value is set via CLI."""

    path: str
    encrypted: bool = False


@dataclass
class SetupBeforeEvent:
    """Dispatched before setup:upgrade begins work."""

    dry_run: bool = False


@dataclass
class SetupCompleteEvent:
    """Dispatched after setup:upgrade finishes all work."""

    result: Any = None  # SetupResult (avoid circular import with setup.py)
    dry_run: bool = False


@dataclass
class MigrationAppliedEvent:
    """Dispatched after a single SQL migration is applied."""

    version: str
    module: str
    path: Path


@dataclass
class DataPatchAppliedEvent:
    """Dispatched after a data patch is applied."""

    name: str
    module: str


# --- Routing events ---


@dataclass
class RoutingResolvedEvent:
    """Dispatched after routing successfully resolves to an agent_view."""

    context: Any  # RoutingContext (avoid circular import with router.py)
    agent_view_id: int = 0
    matched_router: str = ""
    reason: str = ""
    candidate_count: int = 0


@dataclass
class RoutingAmbiguousEvent:
    """Dispatched when multiple routers match (first still wins)."""

    context: Any  # RoutingContext
    agent_view_id: int = 0
    matched_router: str = ""
    all_routers: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class RoutingFailedEvent:
    """Dispatched when no router matches the inbound identity."""

    context: Any  # RoutingContext


# --- Security events ---


@dataclass
class SecurityBreachEvent:
    """Dispatched when an inbound channel rejects a message as a probable security breach
    (e.g. an allow-listed sender failing DMARC = spoof). Observers (e.g. app_monitor's
    ``SecurityBreachAlertObserver``) may alert ops; dispatch is fail-closed regardless."""

    channel: str
    reason: str
    sender: str | None = None
    reference_id: str | None = None
    detail: str | None = None


@dataclass
class MailboxStalledEvent:
    """Dispatched when an inbound channel's shared-mailbox poll is skipped or held by a
    MISCONFIGURATION (not a transient fault), so no mail from that mailbox is delivered until an
    operator reconciles it. Observers (e.g. app_monitor's ``MailboxStalledAlertObserver``) may
    alert ops; dispatch is fail-closed regardless. ``reason`` is one of ``policy_divergence``
    (shared members disagree on mailbox-level activation policy — ``activation_modes`` /
    ``summon_token`` / ``direct_requires_sole_recipient`` / ``mailbox_aliases`` /
    ``allow_bot_collaboration``; ``allowed_senders`` is per-view and does NOT stall — group not
    polled), ``no_bindings`` (routed mode with zero active bindings — mail dropped), or
    ``upn_mismatch`` (configured UPN != resolved mailbox — poll held)."""

    channel: str
    mailbox: str
    reason: str
    detail: str | None = None


@dataclass
class ConnectorStatusChangeAfter:
    """A connector's status moved after a test or a sync (``mcp_gateway``). The toolbox writes the status, so the
    Python caller of ``/admin/mcp_gateway/{test,sync}`` dispatches this (EVT-2), through the one function
    ``apply_sync_result``. ``old`` and ``new`` are statuses (``pending``, ``connecting``, ``connected``,
    ``degraded``, ``error``); ``reason_code`` is the failure code, or ``None`` after a success. No header value."""

    connector_id: int
    identifier: str
    old: str
    new: str
    reason_code: str | None = None


@dataclass
class InboundRouteDropEvent:
    """Per-poll summary of shared-mailbox messages dropped AFTER admission (admitted through the union
    allow-list, DMARC, AND mailbox-level activation, then dropped downstream by routing/per-view
    refinement). ``channel`` parameterizes it (like MailboxStalledEvent) so it stays
    framework-generic. Counts are per unique sender per poll. Purely observational — NOT a
    misconfiguration alert; no alerting observer is wired by default (drops are normal traffic).
    Dispatched under ``inbound_route_drop_after`` only when a drop occurred, so it never floods on
    clean polls."""

    channel: str
    mailbox: str
    unroutable: int = 0
    ambiguous: int = 0
    per_view_allowlist: int = 0


# --- Workspace build events ---


@dataclass
class WorkspaceBuildStartedEvent:
    """Dispatched when a workspace build begins (status → building)."""

    agent_view_id: int
    build_id: int


@dataclass
class WorkspaceBuildCompletedEvent:
    """Dispatched after a workspace build completes successfully (status → ready)."""

    agent_view_id: int
    build_id: int
    build_dir: str
    checksum: str
    skipped: bool = False


@dataclass
class WorkspaceBuildFailedEvent:
    """Dispatched when a workspace build fails (status → failed)."""

    agent_view_id: int
    build_id: int
    error: str = ""


@dataclass
class WorkspaceBuildCheckEvent:
    """Dispatched by the consumer before a job runs, to give the
    ``workspace_build`` module a chance to rebuild the workspace if the
    resolved scoped config no longer matches the on-disk build. The observer
    (in the workspace_build module) sets ``error`` to surface failures back to
    the consumer — necessary because ``EventManager.dispatch`` swallows
    observer exceptions, and a silent rebuild failure would let the job run
    with a stale build (the exact bug this event was introduced to fix)."""

    agent_view_id: int
    error: Exception | None = None


# --- Skill events ---


@dataclass
class SkillSyncCompletedEvent:
    """Dispatched after skill:sync finishes scanning disk and updating DB."""

    skills_dir: str
    new: int = 0
    updated: int = 0
    unchanged: int = 0


# --- Credential events ---
#
# Names have NO vendor prefix: these are core events, and the convention
# (RULES.md EVT-4 / docs/architecture/events.md) reserves `{publisher}_{module}_...` for
# third-party modules. Same shape as job_claim_after, module_register_before.


@dataclass
class CredentialRegisteredEvent:
    """Dispatched after ``credential:register`` upserts a credential row."""

    scope: str
    credential_id: int
    label: str
    credentials: dict[str, Any] = field(repr=False, default_factory=dict)
    type: str = "oauth"


@dataclass
class CredentialRefreshedEvent:
    """Dispatched after ``credential:refresh`` re-authenticates and updates the row."""

    scope: str
    credential_id: int
    label: str
    credentials: dict[str, Any] = field(repr=False, default_factory=dict)
    type: str = "oauth"


@dataclass
class CredentialAuthFailedEvent:
    """Dispatched when a runtime auth failure flips a credential to ``status='error'``."""

    scope: str
    credential_id: int
    error_msg: str
    job_id: int | None = None


@dataclass
class CredentialUsageLimitedEvent:
    """Dispatched when a session/usage/rate limit throttles a credential (a temporary
    cooldown via ``throttled_until`` — the row stays ``status='ok'`` and recovers
    automatically). ``reset_at`` is the naive-UTC time the throttle lifts."""

    scope: str
    credential_id: int
    error_msg: str
    reset_at: datetime | None = None
    job_id: int | None = None


@dataclass
class CredentialAuthThrottledEvent:
    """Dispatched when a TRANSIENT auth failure (e.g. a revoked/stale access token)
    throttles a credential instead of poisoning it — ``throttled_until`` is set,
    ``status`` stays ``'ok'``, and it auto-recovers. Distinct from
    ``CredentialAuthFailedEvent`` (permanent poison) and from
    ``CredentialUsageLimitedEvent`` (a quota limit, not a credential problem)."""

    scope: str
    credential_id: int
    error_msg: str
    throttled_until: datetime | None = None
    job_id: int | None = None


# --- Schedule events (AG-67, docs/architecture/schedules.md) ---
# No payload carries the prompt, the title or the rule (EVT-3): an observer re-reads the row.


@dataclass
class ScheduleSaveBeforeEvent:
    """Dispatched with ``dispatch_with_result`` before a schedule row is written (``_before``
    case 1). An observer sets ``veto = True`` to refuse the save; a failed observer refuses
    it too (fail closed). ``schedule_id`` is None for a new row."""

    schedule_id: int | None
    source: str
    agent_view_id: int | None
    owner_user_id: int | None
    owner_agent_view_id: int | None
    actor: str
    veto: bool = False


@dataclass
class ScheduleSavedEvent:
    """``schedule_save_after``: dispatched after a schedule save commits."""

    schedule_id: int
    source: str
    agent_view_id: int | None
    actor: str
    created: bool


@dataclass
class ScheduleDeletedEvent:
    """``schedule_delete_after``: dispatched after the commit that removed the row."""

    schedule_id: int
    source: str
    agent_view_id: int | None
    actor: str


@dataclass
class ScheduleRunBeforeEvent:
    """``schedule_run_before``: dispatched with ``dispatch_with_result`` inside the row-locked
    transaction, after every check passed and just before the job is published (``_before``
    case 1). ``veto = True`` or a failed observer ends the attempt with no run. An observer
    must not commit, and must not write the schedule row. ``fire_at`` is naive UTC."""

    schedule_id: int
    source: str
    agent_view_id: int | None
    fire_at: datetime
    actor: str
    veto: bool = False


@dataclass
class ScheduleRunEvent:
    """``schedule_run_after``: dispatched after the commit that published the job, and only then."""

    schedule_id: int
    job_id: int
    source: str
    agent_view_id: int | None
    fire_at: datetime
    actor: str


@dataclass
class ScheduleShareEvent:
    """``schedule_share_after``: a user was added to (``added``) or removed from a schedule."""

    schedule_id: int
    user_id: int
    added: bool
    actor: str


@dataclass
class ScheduleOwnerChangedEvent:
    """``schedule_owner_change_after``: dispatched after an owner change commits."""

    schedule_id: int
    old_owner_user_id: int | None
    old_owner_agent_view_id: int | None
    new_owner_user_id: int
    actor: str


# --- Mail and account events ---
# Ids, a kind and a reason only: never an address, a token, a link or a message text (EVT-3).


@dataclass
class MailSentEvent:
    """``mail_send_after``: the relay accepted a mail. ``kind`` is ``account_invite``,
    ``account_reset``, ``alert`` or ``other``; ``user_id`` is the recipient account, else None."""

    kind: str
    user_id: int | None


@dataclass
class MailSendFailedEvent:
    """``mail_send_fail_after``: the relay did not accept a mail. ``reason`` is a ``MailFailReason``."""

    kind: str
    user_id: int | None
    reason: str


@dataclass
class AccountInvitedEvent:
    """``account_invite_after``: an invitation was issued (``resent``: a new link for a pending account)."""

    user_id: int
    actor_user_id: int | None  # None: a system or CLI action
    resent: bool


@dataclass
class AccountInviteRevokedEvent:
    """``account_invite_revoke_after``: a pending invited account was deleted."""

    user_id: int
    actor_user_id: int | None


@dataclass
class AccountInviteAcceptedEvent:
    """``account_invite_accept_after``: an invited user set the first password."""

    user_id: int


@dataclass
class AccountPasswordResetRequestedEvent:
    """``account_password_reset_request_after``: a reset link was issued; ``actor_user_id`` is the
    admin who sent it, None for a self-service request or a system action. An unknown address dispatches nothing."""

    user_id: int
    actor_user_id: int | None


@dataclass
class AccountPasswordResetEvent:
    """``account_password_reset_after``: a reset link was redeemed and the password changed."""

    user_id: int
