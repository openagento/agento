# Agento — AI Agent Framework

Use ASD-STE100 Simplified Technical English like words for communitaction.

Automates Jira tasks using AI agents (Claude Code, OpenAI Codex, Pi) in Docker containers with Magento-inspired modular architecture. The set of agents is open — see [docs/architecture/harness-contract.md](docs/architecture/harness-contract.md).

**Rules:** before you plan, write, or review a change, read [RULES.md](RULES.md). Cite rules by ID.

## What we care about most

Ranked. When two goals conflict, the higher goal wins.

1. **Zero trust** — the agent holds no tool credential. Tool secrets live only in the toolbox. The backend (`cron`, `web`) is trusted; the runner is the boundary. (SEC)
2. **Mechanism vs meaning** — the framework is mechanism and names no vendor. Modules give meaning. (PLC)
3. **Least privilege** — every tool is declared, off unless enabled, and gated per tool. (TBX)
4. **Disableable modules** — a module can be turned off. Its dependencies are declared. (MOD)
5. **Simplicity** — the simplest thing that works. No dead code. Close the class, not the instance. (CODE, CLS)
6. **Tests and docs travel with the change.** (TST, DOC)

## Key Conventions

- **Agents:** the framework defines the **harness contract** (`CommandBuilder`, `WorkspaceAdapter`, `CredentialAuthenticator`, `AgentHarnessAdapter`). Agent modules implement it and register through one `agent_harnesses` entry in `di.json`. Three independent axes: **harness** (the program driving the agent) / **provider** (the model-API vendor) / **model**. See [docs/architecture/harness-contract.md](docs/architecture/harness-contract.md).
- **CLI:** `bin/agento <command>` — Magento-like CLI
- **Core modules:** `src/agento/modules/<name>/` with `module.json` — ship with framework
- **User modules:** `app/code/<name>/` with `module.json` + `config.json` — per-deployment, gitignored
- **Module dependencies:** `sequence` in `module.json` lists the modules this module needs (MOD-1). Prefer framework code + events over inter-module imports; every module must stay safely disableable.
- **Harness runtime config:** a harness reads only its own module's fields listed in `di.json` `runtime_config_fields`, as `HarnessRunContext.harness_config` and `prepare_workspace(..., harness_config=…)` (SEC-3). An `obscure` field — or one whose schema cannot be proven safe — is rejected by `module:validate` and again at registration. Each shipped harness uses this seam for one **native-config passthrough** field — `claude/settings` (JSON), `codex/config` (TOML), `pi/settings` (JSON) — deep-merged over the block Agento generates. See [docs/architecture/harness-contract.md](docs/architecture/harness-contract.md).
- **Config:** 3-level fallback: ENV (`CONFIG__MODULE__PATH`) → DB (`core_config_data`) → `config.json`. Per-agent_view scoped config via `scope='agent_view'` in DB.
- **Panel languages:** the panel texts are messages in JSON catalogs, composed by `framework/i18n` (no library): `ui` and `panel` are built in (`en` source, `pl`), and a module declares its own in `i18n.json` (`languages`, `catalog`, `packs`, `overrides`; source < pack < override). `system.json` and `acl.json` texts are the English source under derived keys. A user's language is `user.ui_locale`, else `admin/locale/language`, else `en`. Every panel API refusal has a `code` (`api.error(..., code=)`, guarded by `tests/unit/test_refusal_contract.py`); the panel shows a text by code, never the server's text. See [docs/development/i18n.md](docs/development/i18n.md).
- **Config testers:** a `system.json` field may declare a `tester` (`smtp`, `http`, a toolbox probe, or `local`). Surfaced as the **Test** button in the admin panel (every kind, `local` included) and `config:test <path>`. The probe runs where the credential already lives (CFG-3). See [docs/config/testers.md](docs/config/testers.md).
- **Concurrent execution:** `AGENTO_CONSUMER_MAX_WORKERS` env var (default 10). Per-run isolation makes concurrent runs safe. The target is **100–200 parallel jobs** in one deployment: per-run database writes are batched or coalesced, locks are row locks in one order, and every per-run buffer has a bound (RULES.md SCL-1; proven by `tests/integration/test_delta_scale.py` and `tests/integration/test_orchestration_scale.py`). The consumer borrows DB connections from `db.pooled` (idle cap = max workers) and sends each run to a `runner-<i>` service over a Unix socket (`AGENTO_RUNNER_COUNT`, default 1; drain first before you lower it); compose sets MySQL `max_connections` to 600. See [docs/architecture/runner.md](docs/architecture/runner.md).
- **Consumer hot-reload:** every `AGENTO_CONSUMER_POLL_INTERVAL` (5s default) the consumer re-runs `bootstrap()` when idle — `mo:en/mo:di`, `config:set`, and `app/code/` edits apply live without restart. Caveat: edits to core module Python code (`src/agento/modules/`) still require a process restart due to `sys.modules` caching.
- **Cron container env contract:** Any env var the cron/consumer needs from `docker-compose` must use the `AGENTO_*` prefix (e.g. `AGENTO_CONSUMER_MAX_WORKERS`). The entrypoint whitelist only persists `AGENTO_*`, `MYSQL_*`, `CONFIG__*`, `TZ`, `PYTHONPATH`, `PROVIDER`, `DISABLE_LLM`, and `DISABLE_AUTOUPDATER`, into one root-only env file that the launcher imports before it drops to `agent` — non-prefixed framework knobs are silently dropped. No agent runs in cron (the runner runs them), so the consumer may hold the store in its environment. See [docs/architecture/cron-env-contract.md](docs/architecture/cron-env-contract.md).
- **Routing:** Ingress identities map inbound requests to agent_views. Channels auto-resolve via `resolve_agent_view()` before publishing. The **Outlook** channel routes by mailbox→agent_view: a mailbox UPN owned by exactly one view is **direct mode** (the mailbox identifies the view); a UPN **shared by ≥2 views** is **routed mode** — polled once and each message routed to a view by matching the normalized sender against `outlook_sender` ingress bindings (regex `fullmatch`, highest `--priority` wins; a tie between different views is ambiguous → no job). See [docs/modules/outlook.md](docs/modules/outlook.md). Outlook reads are additionally bound to the triggering job's own message (privacy by construction), and the mailbox-enumeration tools (`outlook_search_messages`/`outlook_get_new_messages`) were removed. Enabling the **opt-in** `outlook_list_thread` tool is the **single** gate for thread read: it registers the tool *and* widens READ scope to the trigger's **own conversation only** — the thread is derived from the trusted trigger (never an agent-supplied id), and each message is authorized (allow-listed + DMARC-`pass` inbound, or physically-in-Sent-Items outbound); ACTIONS (reply/mark_processed) stay bound to the trigger. There is deliberately no second config switch. `outlook/thread_read_max_messages` (default 50, cap 200) bounds enumeration.
- **Per-job runtime:** a job may PIN its own harness/model — `publish(..., harness=, model=)` or `job:set-runtime` (TODO jobs only). The consumer resolves harness/provider/model at CLAIM time and writes them to the row, so FAILED/DEAD/retried rows record what the run used; `job.provider` marks a committed snapshot that a retry reuses. See [docs/cli/job-runtime.md](docs/cli/job-runtime.md).
- **Connectors:** the opt-in `mcp_gateway` module keeps a remote MCP server as a **connector**. The toolbox holds its credential (Python never decrypts `secret_headers`), reads its tools and serves them as normal tools: off until enabled, reviewed, labelled, audited, one guarded fetch (https, no redirect, DNS checked at connect). **Direct MCP servers do not exist:** `agent_view/mcp/servers` is removed, `native_config` fields (`claude/settings`, `codex/config`, `pi/settings`) refuse `mcpServers`/`mcp_servers`, and a run whose written config has another MCP server than the toolbox does not start (`refuse_direct_mcp_servers`). A harness adapter must implement `direct_mcp_servers`. Stdio is not supported. See [docs/modules/mcp_gateway.md](docs/modules/mcp_gateway.md) and DECISIONS.md D-MCP-GW-1.
- **Sub-agents:** the opt-in `subagent` module adds `agent_run` / `agent_result`. A child is a normal `job` row with `parent_job_id` and `depth` (max 3; a 4th spawn gets `sorry, max 3 nested subagents levels`). The caller's job, view and depth come from the `toolbox_capability` row, never from args. The target is the caller's own view or one listed in `subagent/allowed_agent_views` (the operator's consent that view A's prompts drive view B's tools). `agent_result` and `agent_run(job_id=…)` reach only a job delegated from the caller's own line, in its thread; any other id gets `job not found or not accessible`. With `subagent/wake_parent` on (default) the parent ends its turn and a `followup` wake job resumes it when its children end. A delegated job cannot call `schedule_followup`. See [docs/modules/subagent.md](docs/modules/subagent.md).
- **Schedules:** the framework owns the generic `schedule` table (RRULE + `starts_at` + `timezone`), the engine (`framework/schedule/engine.py`, python-dateutil; `validate()` runs in a child process with a 2 s deadline) and `scheduler:tick` (every minute, phase A finalizes soft deletes, phase B fires due rows through one `tick.fire()` that Run now shares). Modules give meaning through di.json `schedule_sources`; a row of a disabled module's source is not touched. Jira periodic tasks are RRULE rows of source `jira_periodic` (no cron compat). The opt-in `scheduler` module adds user and agent schedules: per-row rights (`acl: self`), share/owner, the panel page and the tools `schedule_create/update/list/delete`; a schedule is a channel, so its runs share one conversation that owner and members may read. Any write that changes `rrule`/`starts_at`/`timezone` clears `next_fire_at` and `anchor_local`. A panel user attaches files to a schedule (`schedule.attachments`, `FireSpec.attachments`): every run gets them under `./shared/attachments/`; staging is `framework/uploads.py` (owner `s<schedule_id>`), and `scheduler:sweep-uploads` is its one remover. See [docs/architecture/schedules.md](docs/architecture/schedules.md) and [docs/modules/scheduler.md](docs/modules/scheduler.md).
- **Threads:** every job gets a thread at insert, `(agent_view_id, sha1(ref))`. A thread is one Jira issue, one mail conversation (only while `outlook_list_thread` is on), one PR, or one panel conversation (1:1). The depth-0 jobs of a thread are one line, and each sub-agent starts its own line. A line runs one turn at a time, and each turn resumes the session of the line's last finished turn (`jira/resume_session` = 0 gives a fresh one; a resume whose session file is missing starts fresh). The runs of a thread share `./shared`, which points to `_threads/<key>/shared` (random 128-bit key, group `THREAD_GID` 19990). Only the toolbox writes `downloads/`. See [docs/architecture/threads.md](docs/architecture/threads.md).
- **Agent view config:** Scoped DB paths `agent_view/harness`, `agent_view/provider`, `agent_view/model`, `agent_view/scheduling/priority`, `agent_view/instructions/agents_md`, `agent_view/instructions/soul_md` — resolved with agent_view → workspace → global fallback. `harness`/`provider` are `select` fields whose options come from the enabled modules' `agent_harnesses` declarations (`options_source`), not from a hardcoded list. Pre-0.15 configs that set only `agent_view/provider` (which then held the harness id) still work — see [docs/architecture/harness-contract.md](docs/architecture/harness-contract.md).
- **Security:** target model — the toolbox holds tool credentials; the agent holds no tool credential, only its own harness credential in its per-run HOME and its run's toolbox capability. Every MCP session and every `/api` route needs a **capability token**; the toolbox takes `agent_view_id`/`job_id` from the `toolbox_capability` row, never from the caller. Every tool call, on MCP and on `POST /internal/tools/{name}:invoke`, goes through one dispatcher that re-checks the capability, its source and `is_enabled` **per call** and writes a `tool_invocation` audit row first; each token carries `allowed_transports` with no default ([docs/architecture/auth-context.md](docs/architecture/auth-context.md)). The toolbox `/admin/*` routes (artifact store administration) take only a **viewless** `internal_rest` capability, which only the backend (`web`, `cron`) can mint; no profile lists the `admin` endpoint, so no agent capability reaches it, and the actor is the row's `subject_id` (`service:…`), never a body field. A minted token is a credential: never in argv, a log, or shell history ([docs/cli/capability.md](docs/cli/capability.md)). A `system.json` field with `"access": "toolbox_only"` is never resolved by Python, and `"allowEnv": false` refuses the `CONFIG__*` source. Today's remaining gaps (a co-tenant run can read another run's capability) are listed in [docs/architecture/zero-trust.md](docs/architecture/zero-trust.md#known-exceptions-and-debt). **`web` and `proxy`**: `proxy` (Caddy, `src/agento/framework/docker/proxy/`) is the only container besides `artifacts` on the artifacts `default` network; it strips every caller-supplied `X-Agento-*` and identity header and authenticates its `forward_auth` subrequests with a secret that only `proxy` and `web` can read. No agent reaches `web` (it sits on `db-net` and `web-net`; agents on `exec-net`), but `toolbox` and `cron` do, so it trusts no identity or forwarding header without that secret — reachability is not a trust signal. The proxy logs redact `cap` and `code` query values. `web` serves the panel API (E2): it stores only SHA-256 hashes of session tokens, launch tokens and exchange codes, and mints one single-use `user_session` capability per panel tool call, and one single-use `miniapp` capability per miniapp action (see [docs/architecture/panel.md](docs/architecture/panel.md)). `proxy` also sets `X-Agento-Client-Ip` (the connection address) and sends it with the proxy secret; `web` trusts it only with that secret, for the rate limiter, and it proves no identity. Anonymous account routes (`password-reset/request|confirm`, `invitations/accept`) take a one-time token in the body; the mailed link carries it in the URL fragment (a SEC-10 exception, accepted by the owner, DECISIONS.md D-ACCOUNT-4). Account mail goes from the backend (`framework/mail.py`, `core/smtp_*`) over verified TLS, fail closed; it is text + HTML, the HTML from a checked layout that a module declares in `di.json` `mail_templates` (`${link}` only as a whole `<a href>` or as visible text, never inside an `<a>` with another `href`), the words from the `panel` keys `mail.*`, with no event that changes a mail (DECISIONS.md D-MAIL-1, [docs/development/account-mail.md](docs/development/account-mail.md)) (legacy `app_monitor` alerts keep their own `alerts/smtp_tls`, see [core-config-data.md](docs/config/core-config-data.md#legacy-paths)). `web` and `cron` are one trusted backend: the same `env_file` (with `AGENTO_ENCRYPTION_KEY`) and one DB user; only the `runner-<i>` services hold no secret (DECISIONS.md D-BACKEND-1). A panel re-login of a harness credential runs the vendor CLI in a runner, not in `web`; `web` encrypts the pasted code with the key ([docs/architecture/zero-trust.md](docs/architecture/zero-trust.md#what-the-backend-holds)). Tools and skills are opt-in: available only when `is_enabled` resolves to `1` for the scope (agent_view > workspace > default). See [docs/tools/adding-a-tool.md](docs/tools/adding-a-tool.md).
- **Requester link:** with `agent_view/identity/link_requesters` on (default off), a channel job links to a panel user (`job.requester_user_id`) by an admin's mapping (`user_identity`, `user:map`, Edit user → Channels) or, for `account`/`domain` trust, by the e-mail that is the username (`framework/access/identity.py`, one rule, one named lock, `user:link-requesters --pending` repairs). A link grants reader rights only (read, unblock), never post, a credential or a tool; a channel with `conversation_access` decides alone; the flag off or lost view reach ends it at once; an unmap or a rename removes that mapping or e-mail match, and the user still reads a thread while another of its jobs links to them. A run label names a linked user only for a job of the conversation's own view. See [docs/config/identity.md](docs/config/identity.md) and DECISIONS.md D-IDENTITY-1..4.
- **DB tables:** `credential` (ex-`oauth_token`) is keyed by `scope` — one credential pool per `(harness, provider)` pair that needs one.
- **Versioned artifacts:** the `versioned_artifacts` module stores file trees as drafts / immutable
  versions / an atomic `current` pointer. Git is the storage engine and **must never leak into the
  public contract** — no `repository`, `branch`, `commit`, `merge`, `rebase`, `checkout`, `worktree`
  or `ref` in a tool name, parameter, response field or error message. The store is mounted into the
  **toolbox only** (the agent container has no path to it, and no generic `git` operation on the
  store is exposed to the agent — it never receives `git(command)`), and only `service.js` may reach
  the Git backend — an import-layering test enforces that boundary. The agent owns the **whole
  lifecycle** — init → draft → version → publish → next draft — with no operator step in it.
  Only an agent creates an artifact: there is no `artifact:init`. A panel user lists artifacts,
  reads the history and makes a version current (also a rollback) through the panel API
  `/api/versioned_artifacts/` (leaves `versioned_artifacts`, `versioned_artifacts.publish`); `web` reaches the store only through
  the toolbox `/admin` endpoint.
  Creation is free, and ownership is **in the store**, not in the name: `init` writes the calling
  `agent_view_id` into an `owner` marker beside the artifact, and a caller may use what it owns plus
  whatever `allowed_artifacts` grants it — which is how one agent_view is handed another's artifact.
  An artifact with no marker is usable **only** through `allowed_artifacts`, which is what makes the
  change need no migration. The code an agent asks for is a **wish**: a taken name is answered with
  the next free `-N` (appended, never spliced over a trailing number) and the returned code is the
  identity — an operator-named code (`allowed_artifacts`) is exempt and gets
  `ARTIFACT_ALREADY_EXISTS` instead, because renaming it would publish at an address nobody chose.
  Bounded by `limits/max_agent_artifacts` counted over the artifacts that caller may **use**, never
  over the store (a store-wide count is a cross-view cardinality oracle, and, with delete reachable
  only by an operator, a lockout of every other view until a human intervenes). Destruction is the
  one lifecycle step the agent does NOT own: the panel delete (leaf `versioned_artifacts.delete`), under
  the retention lock, revokes the live launches first, then removes the store and the published
  tree (toolbox, audit row), then the row, then dispatches `artifact_delete_after` (the `miniapps`
  observer drops its approvals); there is no tool equivalent. Share auth is the cron
  `artifact:auth` command (through `/admin`); the password is shown once and never read back.
  `agent_view_id` is asserted by the caller on the SSE URL,
  so ownership **scopes**, it does not authorize — see ROADMAP.md. Note `save_version`, not `publish`, is the HTTP exposure boundary: every saved version
  is materialized under `published/<code>/v/<id>/` and served; `publish` only moves `current`. The agent edits a **copy**: `create_draft` /
  `materialize` write the tree onto its own workspace (the *desk*) and `save_version` copies it back,
  so no tool takes a filesystem path and there is no file-level tool on the store. A fourth
  compose service, **`artifacts`**, serves the published tree over plain `node:http` from
  `server/` (never `toolbox/`, which `config-loader.js` imports wholesale into the secrets
  container). It declares **no `networks:` key** — Compose leaves it on the project
  `default` network, which it shares with `proxy` alone, while every other service names
  `db-net`, `exec-net` or `web-net` — carries no `env_file:`/`environment:`, mounts
  `storage/versioned-artifacts/published` and `app/etc` read-only, and publishes **no host
  port**: `proxy` is the only route to its files — one `networks:` line added for consistency would let every agent in every
  agent_view read every artifact over HTTP with `allowed_artifacts` bypassed and no audit row.
  Disabling the module must stop the serving: the server re-reads `app/etc/modules.json` per
  request and answers **503** everywhere when `versioned_artifacts` is `false`, while an absent
  file, absent key or unparseable file mean **serve** — that mirrors module enablement, not the
  `is_enabled` tool gate, which is the one that fails closed. See
  [docs/modules/versioned-artifacts.md](docs/modules/versioned-artifacts.md).
- **Miniapps:** the `miniapps` module runs a versioned artifact version as a panel-launched app. A version is
  **saved**, **reachable** (served only under a live launch or a share) or **approved** (a `miniapp_activation` row
  per (artifact, agent_view) that pins one version and its content id); a user with `edit` on the app approves `current`
  in the panel (`/api/miniapps/…`, under the retention lock), with no tool and no CLI equivalent. Rights are **per app**
  (`miniapps/src/rights.py`, D-MINIAPP-3): `view`/`edit`/`remove` = admin, the creator (the `account`-trust requester of
  the job that ran `init`) or a member (user or role, with flags); `execute` in a view = `view` + an approval there + admin,
  or `artifact.launch` and a role tool grant for **every** manifest action. Every route is `acl: "self"`: no `view` is
  404, `view` without the right is 403. A launch
  serves the approved version and pins its `allowed_actions`; a preview serves `current` with no action; a toolbox
  failure is 503, never a files-only guess. An action goes panel → `web` → one single-use `miniapp` capability whose
  `tool_ceiling` is the launch's actions; the toolbox `launch` checker re-checks the launch, `view`, the approval and
  (non-admin) `artifact.launch` plus every manifest tool grant per call; admin bypasses the grants, never `is_enabled`
  or `allowed_actions`. A miniapp never gets `internal_rest`, and no raw
  bearer reaches the page. The SDK bridge binds on `event.source` (all apps share one origin) and never posts to
  `'*'`. Basic-auth shares live on their own origin per share, `<token>.<AGENTO_SHARE_HOST>`, served by `artifacts`,
  never on the apps origin; the apps origin serves only `/a/<code>/v/<id>/…`, with no `current` route. Retention
  keeps versions a live launch or an approval pins, under the named lock `va_ret:<sha1(code)>` that `create_launch` also takes.
  See [docs/modules/miniapps.md](docs/modules/miniapps.md).
- **Frontend:** `frontend/` builds the static panel (React) and the miniapp kit; `proxy` serves the panel on the panel origin (only `/api/*` and `/health` go to `web`) and the kit at `/_ui/<version>/` on the apps origin, both mounted read-only from the installed package. A released kit version is immutable — bump the kit version to change it. Only a **core** module may ship `panel/index.ts`, shown only while its own probe GET answers 2xx. The CSRF token lives in memory only, and the launch exchange code only in a form POST. `bin/test` step 9 runs `npm test`. See [docs/development/frontend.md](docs/development/frontend.md).
- **Setup:** `setup:upgrade` on deploy — **validates enabled module manifests first** (aborts before any DB change if a manifest is invalid, e.g. a tool missing `toolset`), then applies schema migrations, data patches, runs module onboarding (strict: complete, disable+dependents, or quit). Use `--skip-onboarding` for CI/CD. `bin/test` runs the same `module:validate` check. Manual alternative: pre-set config values via `config:set`. See [docs/cli/onboarding.md](docs/cli/onboarding.md).
- **Module setup files:** `sql/*.sql` (schema migrations), `data_patch.json` (data patches), `cron.json` (cron jobs), `di.json` onboarding (interactive external system setup)
- **Migration tracking:** `schema_migration` table (with `module` column), `data_patch` table
- **Events:** named `{subject}_{verb}_{before|after}`; framework and core-module event classes live in `framework/events.py`, and observers are declared in `events.json`. See [docs/architecture/events.md](docs/architecture/events.md).
- **Logs:** consumer → JSON structured, publisher/sync → text. Never delete while consumer runs.
- **Module logger output:** `get_logger(name, log_file)` also attaches its handlers to every logger named in `log.ATTACHED_NAMESPACES` (today `agento.modules.app_monitor` only), so those records persist in the same file. A namespace joins only after its `exc_info=True` sites are audited (SEC-6); see ROADMAP.md for the deferred widening.
- **Code via volume mounts (Magento-like distribution)** — every project owns a `pyproject.toml` (composer.json equivalent) pinned to `agento-core==X.Y.Z` and a per-project `.venv/` (`vendor/` equivalent). Containers bind-mount `<project>/.venv/lib/python3.12/site-packages/agento` (read-only) into `/opt/agento-src/agento`, so editing source on the host + restarting the container = instant effect (no rebuild). Native deps (cryptography, etc.) live in a container-side venv built from the project's `uv.lock`. Customer images are built locally by `agento install`/`upgrade` from the in-package context at `src/agento/framework/docker/` — no GHCR pulls. Dev compose (`docker/docker-compose.dev.yml`) uses the same thin Dockerfiles with a different build context (repo root). After source changes: `cd docker && docker compose -f docker-compose.dev.yml restart cron runner-1` (Python; add `web` for panel API code) or `… restart toolbox` (JS). Rebuild only for dependency changes (`pyproject.toml` / `package.json`).
- **Docker Compose split** — `docker/docker-compose.yml` is managed (regenerated on `install`/`upgrade`/`module:enable`, DO NOT EDIT). `docker/docker-compose.override.yml` is user-owned — Docker Compose auto-merges both. See [docs/deployment/docker-compose-override.md](docs/deployment/docker-compose-override.md).
- **Upgrade:** `agento upgrade` upgrades the CLI package, bumps `agento-core` in the project's `pyproject.toml`, runs `uv sync`, refreshes `.agento/docker/` build context + `docker-compose.yml`, and rebuilds local Docker images. Use `agento upgrade --version X.Y.Z` to pin a specific version, `--no-build` to skip image rebuild (CI), `--no-restart` to skip `up -d`.
- **Extensions** — three sources, all gated through `app/etc/modules.json`: (1) PyPI marketplace via `uv add <pkg>` then `agento module:enable <pkg>` — auto-resolves via `.venv/site-packages/<pkg>/`, regenerates compose with the new mount, restarts containers; (2) local under `app/code/<name>/module.json` — already mounted via `app/code:ro`; (3) drop a vendored copy into `app/code/`. Local always shadows PyPI of the same name.

## Commands

Run `uv run bin/agento` with no arguments for the full grouped command list, and `agento <command> --help` for a single command's flags. Written reference (per-command docs, flags, semantics): [docs/cli/README.md](docs/cli/README.md).

The test entry points are not part of the CLI (container restart/rebuild commands are under **Code via volume mounts** above):

```bash
bin/test                                                # all: JSON validation + Python + JS. For LLm use run AGENTO_E2E=1 bin/test
uv run pytest -q                                        # Python only (from repo root)
cd src/agento/toolbox && npm test && cd -               # JS only (vitest, from repo root)
```

## Documentation

Full developer documentation in [docs/](docs/):

- [Getting Started](docs/getting-started.md) — install + first module in 5 minutes
- [CLI Reference](docs/cli/) — all `agento` commands
- [Modules Guide](docs/modules/) — creating and managing modules
- [Config System](docs/config/) — 3-level fallback, encryption, ENV vars
- [Tool Adapters](docs/tools/) — built-in + creating custom adapters
- [Architecture](docs/architecture/) — containers, zero-trust, job queue

## Git

Working with git in this repo — commit message format, PR rules, CI-failure escalation — is described in [GIT-WORKFLOW.md](GIT-WORKFLOW.md). Follow it for every commit and PR.

## Strategic Decisions

Architectural and technical decisions (why httpx, why PyMySQL, idempotency design, etc.) are documented in [DECISIONS.md](DECISIONS.md). Add new decisions there when making non-obvious technical choices.

## Additional References

- [docker/README.md](docker/README.md) — Docker deployment, auth, Playwright setup
- [docker/cron/app/README.md](docker/cron/app/README.md) — Docker cron container internals
- [ROADMAP.md](ROADMAP.md) — framework evolution roadmap
