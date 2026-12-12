# Event-Observer System

Magento-style event-observer pattern for cross-module communication. Modules subscribe to events without direct coupling.

## How It Works

1. **Framework dispatches events** at key lifecycle points (job state changes, module loading, consumer start/stop)
2. **Modules declare observers** in `events.json` — classes with an `execute(event)` method
3. **Bootstrap wires observers** to events from each module's `events.json`
4. **Observers execute synchronously** in deterministic order (by `order` field, then name)
5. **Errors are swallowed** — a failing observer never crashes job processing

## Observer Class

```python
class MyJobFailedObserver:
    def execute(self, event):
        # event is a mutable dataclass — fields depend on event type
        logger.warning("Job %d failed: %s", event.job.id, event.error)
```

Import contracts from `agento.framework.contracts` for type hints:

```python
from agento.framework.contracts import JobFailedEvent

class MyJobFailedObserver:
    def execute(self, event: JobFailedEvent) -> None:
        ...
```

## events.json

Declare observers per event in your module's `events.json` (like Magento's `events.xml`):

```json
{
  "job_fail_after": [
    {
      "name": "mymodule_job_fail_after",
      "class": "src.observers.MyJobFailedObserver",
      "order": 100
    }
  ],
  "job_succeed_after": [
    {
      "name": "mymodule_job_succeed_after",
      "class": "src.observers.MyJobSucceededObserver"
    }
  ]
}
```

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Unique observer name (convention: `{module}_{event}`) |
| `class` | Yes | Dotted path to observer class relative to module dir |
| `order` | No | Execution priority (default 1000, lower = earlier) |

## Event Naming Convention

All event names follow a strict pattern: **`{subject}_{verb}_{before|after}`**

- **`subject`** — the entity or concept: `job`, `consumer`, `module`, `worker`, `config`, `routing`, `workspace_build`, `skill_sync`
- **`verb`** — what happens: `claim`, `fail`, `succeed`, `start`, `stop`, `save`, `load`, `resolve`
- **`before|after`** — timing relative to the action:
  - `_before` — fires before the action commits. Use it only in one of two cases:
    - the observer sets a field that the dispatcher reads back (for example `job_finalize_before.verdict`);
    - the observer does a side effect that must come first (for example `agent_view_run_start_before` writes `AGENTS.md`).
  - `_after` — fires after the action is committed

Examples: `job_claim_after`, `module_register_before`, `workspace_build_complete_after`

**Third-party module events** use: `{publisher}_{module}_{subject}_{verb}_{before|after}` — e.g. `acme_slack_message_send_after`. The publisher prefix prevents collisions.

## Core Events

### Job Lifecycle

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `job_publish_after` | `JobPublishedEvent` | `type, source, reference_id, idempotency_key, agent_view_id, priority, requester` | After job inserted into queue |
| `job_claim_after` | `JobClaimedEvent` | `job` | After job dequeued (status → RUNNING) |
| `job_succeed_after` | `JobSucceededEvent` | `job, summary, agent_type, model, elapsed_ms` | After SUCCESS commit. Observer: the `subagent` parent wake (also on `job_blocked_after`, `job_dead_after`) |
| `job_fail_after` | `JobFailedEvent` | `job, error, elapsed_ms` | On any failure (fires before retry/blocked/dead) |
| `job_retry_after` | `JobRetryingEvent` | `job, error, delay_seconds, elapsed_ms` | After retry scheduled (status → TODO) |
| `job_dead_after` | `JobDeadEvent` | `job, error, elapsed_ms` | After max retries exhausted (status → DEAD); also after a stale recovery marks a job DEAD. Observers: `app_monitor`, the `subagent` parent wake |
| `job_blocked_after` | `JobBlockedEvent` | `job, error, elapsed_ms` | After a *blocked* verdict halts the job without retry (status → FAILED) |
| `job_pause_after` | `JobPausedEvent` | `job` | After CLI `job:pause` pauses a running job (status → PAUSED) |
| `job_resume_after` | `JobResumedEvent` | `job` | After CLI `job:resume` re-queues a paused job (status → TODO) |
| `job_finalize_before` | `JobFinalizeEvent` | `job, job_result, elapsed_ms, verdict` | After `rc=0`, **before** the SUCCESS UPDATE. The mutable `verdict` field lets an observer veto a "ghost success"; **no in-tree observer sets it** — `verdict` stays `None` by default |
| `job_finalize_after` | `JobFinalizeEvent` | `job, job_result, elapsed_ms, verdict` | After the terminal status (`SUCCESS`/`TODO`/`FAILED`/`DEAD`) commits. `verdict=None` (the in-tree default) means SUCCESS; a populated `verdict` — if a future module sets one — means the run was vetoed |
| `job_claim_before` | `JobClaimBeforeEvent` | `job_id, verdict, delay_ms, detach_thread, fresh_session` | Inside the claim transaction, **before** the row goes RUNNING. An observer may set `verdict = ClaimVerdict.DEFER` and a `delay_ms` to hold the job for another tick; `detach_thread` to move the job to its own default thread with no session (`outlook`); `fresh_session` to keep the job in its thread and line but resume no earlier session (`jira`, `jira_periodic_tasks`) |
| `job_defer_after` | `JobDeferAfterEvent` | `job_id, stretch_seq, defer_count, reason` | When a block ends — once per stretch, carrying the number of deferrals it collapsed |
| `execution_start_after` | `ExecutionEvent` | `execution_id, job_id, attempt` | After the run's capabilities commit — the attempt has begun |
| `execution_finish_after` | `ExecutionEvent` | `execution_id, job_id, attempt` | After a transition ends the attempt with a result (`succeeded` / `failed`) |
| `execution_abandon_after` | `ExecutionEvent` | `execution_id, job_id, attempt` | After a transition ends the attempt without one — a pool wait, a pause, a stale recovery |
| `conversation_create_after` | `ConversationCreatedEvent` | `conversation_id, agent_view_id, user_id` | After a new thread commits |
| `conversation_message_after` | `ConversationMessageEvent` | `conversation_id, message_id, job_id` | After a user turn is accepted **and** its job published, so the `job_id` names a job that exists. Dispatched by the call that publishes — the submission, or §4.4's sweep finishing a `pending` message — so an idempotent replay, which publishes nothing, announces nothing |
| `conversation_archive_after` | `ConversationArchivedEvent` | `conversation_id, actor_id, reason` | After a thread is archived. **One event for both paths** — the owner archiving by hand and §10.1 retiring an idle thread — because both go through one service function. `actor_id` is `None` exactly when no human did it; `reason` is `manual` or `idle` |
| `conversation_reactivate_after` | `ConversationReactivatedEvent` | `conversation_id, actor_id` | After an archived thread is brought back |
| `conversation_delete_after` | `ConversationDeletedEvent` | `conversation_id` | After the delete commits. Notification only: the row and everything cascading from it are gone, so an observer has nothing to read and nothing it does can change the outcome |
| `conversation_unblock_after` | `ConversationUnblockedEvent` | `conversation_id, message_id, actor_id` | After an operator releases a thread blocked on a paused turn |

The conversation events carry **ids only** — never a title, a message body or any other raw
external input (EVT-3). An observer that needs the text reads the row it is told about.

**No in-tree observer listens to any of them, and that is deliberate** (EVT-7). Every durable
write in a conversation is elsewhere — the `conversation_event` row, written in the same
transaction as the change, and the framework outbox relayed after it — so an observer here can
only ever be an optional reaction. These events exist as the seam `app/code` and later epics
extend. The `conversation` module ships exactly one observer, on `job_claim_before`, because a
claim veto is a decision and not a reaction.

`job_fail_after` fires on every failure, then one of `job_retry_after`, `job_blocked_after`, or `job_dead_after` also fires.

`job_claim_before` is the **one dispatch in the framework that is not fail-open**: an observer that
raises has not decided "yes", so the job is deferred, not claimed. It runs on the claim's own cursor
inside the claim transaction, so the deferral, the new `scheduled_after` and the bookkeeping commit
together — a deferred job was never RUNNING and its attempt count is untouched. The delay travels in
the event, never in framework config: the framework clamps it to `[250 ms, 30 s]` and rounds it **up**
to whole seconds, because `job.scheduled_after` is a second-precision `TIMESTAMP` and a sub-second
delay would store as no delay at all. See `src/agento/framework/defer.py`.

The three `execution_*` events carry **three ids and nothing else**. An observer that needs
the outcome reads the module's own row; an event that carried the error would put agent
output and exception text in front of every observer of every run (SEC-6). They fire only
**after** the transaction that produced them commits — an observer must not see an attempt a
rollback never started, or an execution a rollback un-ended. The seam that writes the module's
row is `ExecutionFinalizer` (`framework/execution_hooks.py`); with none registered the events
still fire and nothing is written. See [../modules/conversation.md](../modules/conversation.md).

Deferrals are collapsed into a **stretch** (`job_defer_stretch`): one row opened at the first
deferral, bumped at every later one, and announced **once, when the block ends**. A job refused
every poll tick for a minute is one `job_defer_after`, not sixty. `outbox:prune` prunes closed
stretches with the same retention as the outbox; an open stretch is never pruned, whatever its age.

`job_finalize_before` fires after a `rc=0` run, before the SUCCESS commit. The framework's **verdict plumbing stays in place** for future modules: an observer may set `verdict` (a `Verdict` dataclass with `retryable`, `reason: VerifyReason`, `fresh_start`, `detail`, `blocked`); a non-`None` verdict converts the apparent success into a `JobVerificationFailed` exception that routes through the normal retry/blocked/dead path, and `verdict.fresh_start=True` additionally clears `job.session_id` so the next retry starts a fresh agent session. **No in-tree observer uses this today.** The `app_monitor` module ships `McpHealthTelemetryObserver` on this event for **telemetry only** — it records two nullable per-attempt signals (`toolbox_mcp_calls`, `toolbox_mcp_connected`) on the `job` row and optionally emails ops, but never sets a verdict and never disrupts job flow. See [src/agento/modules/app_monitor/README.md](../../src/agento/modules/app_monitor/README.md).

`JobFinalizeEvent.job_result` carries the consumer's `_JobResult`, which now propagates `RunResult.mcp_init` — the provider's CLI self-report of MCP servers visible at session start (`McpInitReport(servers=(McpServerStatus(name, status), …))`, or `None` when the provider exposes no init signal). The `status` strings are the provider CLI's own vocabulary, carried through **verbatim** — the runner transcribes, it never interprets. `app_monitor` maps them tri-state: only `connected` is `TRUE`, only a status the CLI treats as terminal (or a missing `toolbox` entry) is `FALSE`, and anything indeterminate or unrecognized — notably Claude's `pending`, which just means the handshake had not finished when init was printed — is `NULL`. Populating `mcp_init` is part of the runner contract: providers fill it when their CLI exposes it (Claude's `system/init` stream line does; Codex does not — see the app_monitor README).

### Mail and accounts

| Event | Class | Payload | When |
|-------|-------|---------|------|
| `mail_send_after` | `MailSentEvent` | `kind, user_id` | After the relay accepted a mail (`framework/mail.send`). `kind`: `account_invite`, `account_reset`, `alert`, `other`; `user_id`: the recipient account, else `None` |
| `mail_send_fail_after` | `MailSendFailedEvent` | `kind, user_id, reason` | The relay did not accept the mail; the error is raised after it. `reason`: `auth`, `tls`, `refused`, `connect`, `other` |
| `account_invite_after` | `AccountInvitedEvent` | `user_id, actor_user_id, resent` | After an invitation commits (`resent`: a new link for a pending account) |
| `account_invite_revoke_after` | `AccountInviteRevokedEvent` | `user_id, actor_user_id` | After a pending invited account is deleted |
| `account_invite_accept_after` | `AccountInviteAcceptedEvent` | `user_id` | After an invited user set the first password |
| `account_password_reset_request_after` | `AccountPasswordResetRequestedEvent` | `user_id, actor_user_id` | After a reset link is issued. `actor_user_id` is `None` for a self-service request. An unknown or ineligible address dispatches nothing |
| `account_password_reset_after` | `AccountPasswordResetEvent` | `user_id` | After a reset link was redeemed and the password changed |

These events carry **ids, a kind and a reason only** — never an address, a token, a link or a
text of the mail (EVT-3). Each `account_*` event fires right after the account audit line of the
same action. For account mail the `mail_*` events run in the mail pool (2 workers): a slow observer
delays other mail. An observer of `mail_send_fail_after` must not send mail for `kind == "alert"`
(a loop). There is deliberately **no** `*_before` event that changes a mail: the message holds the
token link and the address, so a project brands the mail with a layout and words instead
([account-mail.md](../development/account-mail.md), DECISIONS.md D-MAIL-1). No in-tree observer
listens to them.

### Consumer Lifecycle

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `consumer_start_after` | `ConsumerStartedEvent` | *(none)* | Consumer main loop begins |
| `consumer_stop_before` | `ConsumerStoppingEvent` | *(none)* | Consumer begins graceful shutdown |
| `consumer_reload_after` | `ConsumerReloadedEvent` | `module_count, elapsed_ms` | After per-tick hot-reload completes successfully (skipped when bootstrap raises) |

### Module Lifecycle

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `module_register_before` | `ModuleRegisterEvent` | `name, path, config` | Module loaded, before capabilities |
| `module_load_after` | `ModuleLoadedEvent` | `name, path` | After capabilities registered |
| `module_ready_after` | `ModuleReadyEvent` | `name, path` | All modules loaded, safe to query registries |
| `module_shutdown_before` | `ModuleShutdownEvent` | `name, path` | Graceful shutdown (reverse dependency order) |
| `module_reload_before` | `ModuleReloadEvent` | `name, path` | Per-tick consumer hot-reload (reverse dependency order). Distinct from `module_shutdown_before` — observers expecting genuine shutdown semantics must NOT subscribe here. |

### Config & Setup Lifecycle

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `config_save_after` | `ConfigSavedEvent` | `path, encrypted` | After `config_write.write_config` commits a value (`config:set`, the admin TUI, the panel admin config) |
| `setup_upgrade_before` | `SetupBeforeEvent` | `dry_run` | Before `setup:upgrade` begins work |
| `setup_upgrade_after` | `SetupCompleteEvent` | `result, dry_run` | After `setup:upgrade` finishes all work |
| `migration_apply_after` | `MigrationAppliedEvent` | `version, module, path` | After a SQL migration is applied |
| `data_patch_apply_after` | `DataPatchAppliedEvent` | `name, module` | After a data patch is applied |

### Worker Pool Lifecycle (Phase 9.5)

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `worker_start_after` | `WorkerStartedEvent` | `worker_slot, job_id` | Worker slot begins processing a job |
| `worker_stop_after` | `WorkerStoppedEvent` | `worker_slot, job_id, elapsed_ms` | Worker slot finishes processing |
| `agent_view_run_start_before` | `AgentViewRunStartedEvent` | `job, agent_view_id, provider, model, priority, artifacts_dir` | Before CLI execution (after config files generated) |
| `agent_view_run_finish_after` | `AgentViewRunFinishedEvent` | `job, agent_view_id, provider, model, elapsed_ms, success` | After CLI execution completes |

`agent_view_run_start_before` fires after per-job config files are generated but before the CLI subprocess starts. The `agent_view` module observes this event to write `AGENTS.md` and `SOUL.md` into the artifacts directory.

### Artifacts

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `artifact_delete_after` | `ArtifactDeleteAfterEvent` | `artifact_code` | In `web`, after a panel delete removed the store and committed the `versioned_artifact` row delete. The `miniapps` observer deletes the artifact's approval rows. An observer error does not fail the delete |

### Schedules

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `schedule_save_before` | `ScheduleSaveBeforeEvent` | `schedule_id, source, agent_view_id, owner_user_id, owner_agent_view_id, actor, veto` | Before a schedule is created or changed (`schedule_id` is `None` on create). An observer sets `veto = True` to refuse the save; a failed observer also refuses it (fail closed) |
| `schedule_save_after` | `ScheduleSavedEvent` | `schedule_id, source, agent_view_id, actor, created` | After the save commits |
| `schedule_delete_after` | `ScheduleDeletedEvent` | `schedule_id, source, agent_view_id, actor` | After `scheduler:tick` finalizes a soft-deleted row and commits |
| `schedule_run_before` | `ScheduleRunBeforeEvent` | `schedule_id, source, agent_view_id, fire_at, actor, veto` | Inside the row-locked fire transaction, after the reach, overlap and too-soon checks and just before the job is published. `veto = True` or a failed observer ends the attempt with no run. An observer must not commit or write the schedule row |
| `schedule_run_after` | `ScheduleRunEvent` | `schedule_id, job_id, source, agent_view_id, fire_at, actor` | After the fire commits, right after that job's `job_publish_after` |
| `schedule_share_after` | `ScheduleShareEvent` | `schedule_id, user_id, added, actor` | After a user is added to (`added`) or removed from a schedule's members |
| `schedule_owner_change_after` | `ScheduleOwnerChangedEvent` | `schedule_id, old_owner_user_id, old_owner_agent_view_id, new_owner_user_id, actor` | After the owner of a schedule changes |

No payload carries the prompt, the title or the RRULE (EVT-3). `actor` is `service:cron:scheduler`
for the tick, else the caller's subject. The tick sends **no event** when it disables a row (an
invalid rule, or a rule that has no more fires): it writes `schedule.last_error` and a log line.
See [schedules.md](schedules.md).

### Routing

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `routing_resolve_after` | `RoutingResolvedEvent` | `context, agent_view_id, matched_router, reason, candidate_count` | After routing resolves to an agent_view |
| `routing_ambiguous_after` | `RoutingAmbiguousEvent` | `context, agent_view_id, matched_router, all_routers, reason` | When multiple routers match (first wins) |
| `routing_fail_after` | `RoutingFailedEvent` | `context` | When no router matches the inbound identity |

`routing_ambiguous_after` still resolves (first router wins by order), but flags the ambiguity for observability.

### Inbound Channel Delivery

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `security_breach_after` | `SecurityBreachEvent` | `channel, reason, sender, reference_id, detail` | An inbound channel rejects a message as a probable spoof (e.g. an allow-listed sender failing DMARC) |
| `mailbox_stall_after` | `MailboxStalledEvent` | `channel, mailbox, reason, detail` | A shared mailbox is skipped/held by a **misconfiguration** (not a transient fault), so no mail is delivered until an operator reconciles it |
| `inbound_route_drop_after` | `InboundRouteDropEvent` | `channel, mailbox, unroutable, ambiguous, per_view_allowlist` | Per-poll summary of shared-mailbox senders dropped AFTER admission (union allow-list + DMARC + activation passed) by routing / per-view refinement. Counts are **per unique sender per poll** (routing decisions are memoized), not per message. Dispatched only when a drop occurred |

`mailbox_stall_after.reason` is one of: `policy_divergence` (shared-mailbox members disagree on **mailbox-level activation** policy — `activation_modes` / `summon_token` / `direct_requires_sole_recipient` / `mailbox_aliases` / `allow_bot_collaboration`; `allowed_senders` is per-view and does NOT stall — the group is not polled), `no_bindings` (routed mode with zero active `outlook_sender` bindings — mail is dropped and the cursor advances), or `upn_mismatch` (the configured mailbox UPN disagrees with the resolved mailbox — the poll is held). `security_breach_after` and `mailbox_stall_after` are dispatched by the **outlook** channel and observed by `app_monitor` (`SecurityBreachAlertObserver` / `MailboxStalledAlertObserver`), which email ops when SMTP alerting is configured. `inbound_route_drop_after` is **purely observational** — no alerting observer is wired (post-route drops are normal traffic; the per-reason counts are also emitted as an "Outlook routed-poll drop summary" log line). All three are internal events (defined in `framework/events.py`, not re-exported from `framework/contracts/`); dispatch is fail-closed regardless of whether any observer is registered.

### Workspace Build Lifecycle (Phase 10.5a)

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `workspace_build_check_before` | `WorkspaceBuildCheckEvent` | `agent_view_id, error` | Consumer dispatches at job-claim time, before copying `current/` into the per-job artifacts dir. Observer rebuilds if checksum drifted; sets `error` on failure so consumer can re-raise (dispatch swallows exceptions). |
| `workspace_build_start_after` | `WorkspaceBuildStartedEvent` | `agent_view_id, build_id` | After build record inserted (status → building) |
| `workspace_build_complete_after` | `WorkspaceBuildCompletedEvent` | `agent_view_id, build_id, build_dir, checksum, skipped` | After build succeeds (status → ready) or skipped (identical checksum) |
| `workspace_build_fail_after` | `WorkspaceBuildFailedEvent` | `agent_view_id, build_id, error` | After build fails (status → failed) |

`workspace_build_complete_after` fires both for new builds and for skipped builds (when `skipped=True`, the checksum matched an existing ready build). The `skipped` flag lets observers distinguish the two cases.

`workspace_build_check_before` is the freshness gate: `execute_build` short-circuits when the resolved scoped-config checksum matches the on-disk build (~ms). It rebuilds when anything affecting the build changed — provider switch, model, skills, instructions, persistent-path contract drift across `agento-core` upgrades.

### Skill Lifecycle (Phase 10.5a)

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `skill_sync_complete_after` | `SkillSyncCompletedEvent` | `skills_dir, new, updated, unchanged` | After `skill:sync` finishes scanning disk and updating DB |

`skill_sync_complete_after` fires after the DB commit in `sync_skills()`. Observers can use it to trigger workspace rebuilds when skill content changes (Phase 10.5b).

### Credential Pool Lifecycle

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `credential_register_after` | `CredentialRegisteredEvent` | `scope, credential_id, label, credentials, type` | A credential was registered via `credential:register`, or re-logged from the panel by the `credential:web-login` worker (one shared function, `register_credential_and_dispatch`) |
| `credential_refresh_after` | `CredentialRefreshedEvent` | `scope, credential_id, label, credentials, type` | A credential was re-authenticated via `credential:refresh` |
| `credential_auth_failed_after` | `CredentialAuthFailedEvent` | `scope, credential_id, error_msg, job_id` | A runtime auth failure flips a credential to `status='error'` (permanent poison) |
| `credential_usage_limited_after` | `CredentialUsageLimitedEvent` | `scope, credential_id, error_msg, reset_at, job_id` | A session/usage/rate limit throttles a credential via `throttled_until` (temporary cooldown; `status` stays `'ok'`) |
| `credential_auth_throttled_after` | `CredentialAuthThrottledEvent` | `scope, credential_id, error_msg, throttled_until, job_id` | A **transient** auth failure (revoked/stale access token) throttles a credential via `throttled_until` (`status` stays `'ok'`; no poison) |

### Connector status

| Event | Data Class | Fields | When |
|-------|-----------|--------|------|
| `connector_status_change_after` | `ConnectorStatusChangeAfter` | `connector_id, identifier, old, new, reason_code` | The status of an MCP connector moved after a test or a sync (one function, `apply_sync_result`, for web, CLI and cron). `app_monitor` alerts on it |

**Removed in v0.17:** the pre-0.15 names (`token_register_after`, `token_refresh_after`,
`token_auth_failed_after`, `token_usage_limited_after`, `token_auth_throttled_after`) and their
`Token*Event` payloads. An observer bound to a `token_*` name gets no event. Bind it to the
`credential_*` name and read `scope` / `credential_id`.

`credential_usage_limited_after` is distinct from `credential_auth_failed_after`: a usage limit is **temporary**, so the consumer sets `credential.throttled_until = reset_at` (a cooldown the pool skips until it passes — the credential auto-recovers) and the job fails over to another healthy credential, whereas an auth failure **poisons** it (`status='error'`) until an operator or credential-refresh clears it. Both are internal events (defined in `framework/events.py`, not re-exported from `framework/contracts/`).

**Which auth outcome dispatches which.** A credential rejection is routed by the harness's parser
and then by the credential itself: a rotating credential (one with a `refresh_token`) rejected with a
credential-word + `401` / revoked message is **transient** → `credential_auth_throttled_after`; the
same message on a credential with nothing to rotate (an API key) means the credential really is dead
→ `credential_auth_failed_after`; and the known-permanent phrases (`authentication_error`, `OAuth
token has expired`, `Not logged in`) always → `credential_auth_failed_after`. Note that
`401 Invalid authentication credentials` changed sides in 2026-08: it used to poison, and now
throttles when the credential is rotatable, because that is what a concurrent-refresh race produces.
No event contract changed — that is the point of the reclassification.

`credential_auth_throttled_after` is the third member of this family: unlike `credential_auth_failed_after` it does **not** poison the credential (it is usually still live — a revoked/stale *access token* typically means this run got an out-of-date copy), and unlike `credential_usage_limited_after` the cause is a credential rejection rather than a quota. It is deliberately left unbound — in particular it must NOT trigger `workspace_build`'s `ReplaceErroredTokenCredentialsObserver`, which exists to evict a *poisoned* credential's dead payload.

### Config & Setup Lifecycle

`config_save_after` fires only from `config_write.write_config` (`config:set`, the admin TUI and the panel
admin config), not from internal bootstrap config resolution. `web` never runs `bootstrap()`, but
it loads the `events.json` observers of the enabled modules when it composes its routes
(`routes_registry.load_module_observers`), so a panel save reaches the same observers as
`config:set`. Panel sign-in and launches dispatch no event.

## Event Data Mutability

Event data objects are **mutable** — observers can modify fields. Execution order is deterministic via the `order` field, so earlier observers can enrich data for later ones.

## Bootstrap Sequence

```
1. Clear all registries
2. Resolve module order (topological sort)
3. Resolve configs (3-level fallback)
4. For each module (dependency order):
   a. Load observers from events.json
   b. Dispatch module_register_before
   c. Load channels, workflows, agent_harnesses, commands from di.json
   d. Dispatch module_load_after
5. For each module: dispatch module_ready_after
```

Shutdown dispatches `module_shutdown_before` in **reverse** dependency order.

On consumer hot-reload (per-tick re-bootstrap when idle), `module_reload_before` fires in **reverse** dependency order before the registry clear, then `consumer_reload_after` fires once the new manifests are loaded.

## Source Files

| Component | File |
|-----------|------|
| EventManager | [src/agento/framework/event_manager.py](../../src/agento/framework/event_manager.py) |
| Event data classes | [src/agento/framework/events.py](../../src/agento/framework/events.py) |
| Bootstrap wiring | [src/agento/framework/bootstrap.py](../../src/agento/framework/bootstrap.py) |
| Consumer dispatch | [src/agento/framework/consumer.py](../../src/agento/framework/consumer.py) |
| Publisher dispatch | [src/agento/framework/publisher.py](../../src/agento/framework/publisher.py) |
| Setup dispatch | [src/agento/framework/setup.py](../../src/agento/framework/setup.py) |
| Migration dispatch | [src/agento/framework/migrate.py](../../src/agento/framework/migrate.py) |
| Data patch dispatch | [src/agento/framework/data_patch.py](../../src/agento/framework/data_patch.py) |
| CLI dispatch | [src/agento/framework/cli.py](../../src/agento/framework/cli.py) |
| Router dispatch | [src/agento/framework/router.py](../../src/agento/framework/router.py) |
| Builder dispatch | [src/agento/modules/workspace_build/src/builder.py](../../src/agento/modules/workspace_build/src/builder.py) |
| Skill registry dispatch | [src/agento/modules/skill/src/registry.py](../../src/agento/modules/skill/src/registry.py) |
| Example observers | [app/code/_example/src/observers.py](../../app/code/_example/src/observers.py) |

## When to Add an Event

[RULES.md](../../RULES.md) EVT-1 decides when to add an event; a plan writes the decision in its `Extension points` section. EVT-8 decides event or `di.json` protocol, and `_before` or `_after`.

### Account transitions have no event

A password change, a password reset (request and done), an invitation (send, resend, revoke, accept),
a bulk role change and a rename dispatch **no event** (EVT-1). No observer needs one today. The audit
is one structured log line per transition (logger `agento.account_audit`: `event`, `user_id`,
`actor_user_id`; never an e-mail, token, password or IP). Add an event class in `framework/events.py`
when a consumer needs one.
