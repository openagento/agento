# Zero-Trust Credential Model

**Target model:** the toolbox is the only container that holds **tool** credentials (Jira/GitHub
tokens, the tool DB user, SMTP). The AI agent holds no tool credential, only its own harness
credential (OAuth) and its run's toolbox capability token, which buys nothing but the toolbox, scoped
to one agent_view and expiring, with **one documented exception**: the SSH private key used for git,
delivered per run into a private `ssh-agent` and never written to disk — a dated, scoped waiver of
`RULES.md:112`, see [DECISIONS.md](../../DECISIONS.md) (D-SSH-1). **Today the code does not meet this model:** the next section lists every known
gap, including a headless agent that inherits the DB password and the encryption key. Rules:
`RULES.md` SEC-1, SEC-7, SEC-9.

**The store and the agent are in different containers.** No agent runs in `cron`: every vendor CLI starts in a `runner-<i>` container, which has no database credential and no key ([The runner](#the-runner)). So the same-uid hardening in `cron` is removed (2026-10-09, [the table below](#what-the-runner-split-replaced)). The managed crontab is still rendered by root from inputs the agent cannot write ([cron-privileges.md](cron-privileges.md)).

## Known exceptions and debt

This is the one register of security exceptions and gaps. An **accepted** row links a dated
DECISIONS.md entry with the owner's approval. A `Part of the model` row restates what the model
allows. A listed item is not a new review finding, unless a change makes it worse or depends on it. A
gap already in the repo that is not listed is reported as `DEBT`, and the owner adds its row. A gap a
change adds is a finding (`RULES.md` SEC).

| Item | Where | Status |
|---|---|---|
| `bootstrap()` decrypts DEFAULT-scope `obscure` config while it resolves module config, so `cron`, the consumer (each hot-reload), and the CLI hold decrypted secrets for a short time. A field marked `"access": "toolbox_only"` (the Outlook Graph secret, certificate, and certificate password) is never resolved by Python. | `framework/bootstrap.py` | Part of the model (D-BACKEND-2): the backend is trusted. `"access": "toolbox_only"` keeps a field away from Python where a channel needs that ([toolbox-only secret boundary](../security/toolbox-only-secret-boundary.md)) |
| The `jira` observer decrypts an agent_view's `jira/jira_token` in `cron` on each bootstrap until that view's account id is resolved, only to check that it is set. | `modules/jira/src/observers.py` (`module_ready_after`) | Part of the model (D-BACKEND-2) |
| The backend mail sender (`framework/mail.py`) reads the `obscure` SMTP password in `web` and `cron` (account mail, breach alerts). Account mail requires verified TLS and fails closed if the relay offers none. Legacy breach alerts sent through the deprecated `app_monitor/alerts/smtp_*` relay keep their own `alerts/smtp_tls` setting, so with `alerts/smtp_tls=false` they can still go in cleartext (transport policy: [core-config-data.md](../config/core-config-data.md#legacy-paths), [app_monitor README](../../src/agento/modules/app_monitor/README.md)). The sender picks one complete relay, never a mix of `core/smtp_*` and the deprecated `app_monitor/alerts/smtp_*`. The toolbox `email_send` tool keeps its own sender and never reads the legacy paths. | `framework/mail.py`, `modules/app_monitor/src/observers.py` | Part of the model (D-BACKEND-2) |
| Before the release after 1.8.1, a role with `admin.users.create` (not admin) could create an account with a password for any e-mail address, and no record shows who did. With `agent_view/identity/link_requesters` on, such an account reads that e-mail's channel conversations (reader rights only). Since that release only admin sets a password at create. | `framework/access/identity.py`, `accounts.create_user` | Accepted (owner, 2026-12-14, [D-IDENTITY-3](../../DECISIONS.md)): the admin checks the user list before turning the flag on ([user.md](../cli/user.md#requester-links)) |
| `secrets.env` is mounted into the `cron` and `web` services (`env_file`). | `framework/cli/templates/docker-compose.yml` | Part of the model (D-BACKEND-2) |
| `CONFIG__*` ENV values are plaintext in every container that has them. A field with `"allowEnv": false` refuses the ENV source. | ENV level of the config fallback | Part of the model (CFG-1) |
| Concurrent runs shared the `agent` UID, so a shell-capable agent could read a co-tenant's live capability, credential and HOME off disk. | per-run MCP config in the run's artifacts directory, in one `runner-<i>` | Closed on a Linux host — each run has its own uid, and its run dir is `2770` to that uid and the toolbox ([runner.md](runner.md#per-run-uid)). Debt: on Docker Desktop (macOS) the `/workspace` bind mount does not enforce owners or modes, so runs there are not kept apart; and what `agent` leaves world-readable outside a run dir (another view's workspace build) stays readable to every run |
| A run's secrets (its harness credential, env and capability token) cross the runner socket in memory, from the worker to the runner. Never argv, a file or a log. | `framework/runner/` ([runner.md](runner.md)) | Part of the model (SEC-1) |
| Operator code in `app/code` (cron jobs, observers, data patches) runs in `cron` with the database credentials and the key in its environment. | `cron` (the worker) | Accepted — trusted operator code, [DECISIONS.md](../../DECISIONS.md) 2026-10-09 (O4) |
| The attended operator login (`credential:register` on a TTY) started the vendor CLI in `cron`. | `framework/agent_manager/auth.py` | Closed — it runs the panel's login (`start_web_login`) in a runner and reads the code from the operator's terminal (`attended_login`); `cron` starts no CLI (`runner/test_spawn_guard.py`) |
| One-time token in the URL **fragment** of a mailed link (`<core/public_url>/reset#<token>`, `/invite#<token>`). RULES.md SEC-10 says no one-time code in a URL; an e-mail link must carry the code. A fragment is never sent to `web`, `proxy`, a log or `Referer`. Controls: a router loader reads it into memory and clears it with `history.replaceState` on load, before any form shows; it goes only in a POST body; it is single use; it lives 1 h (reset) or 7 days (invite); the database keeps only its SHA-256. `core/public_url` must be an `https://` origin equal to the trusted panel origin, else no account mail is sent. | `frontend/panel/src/fragmentToken.ts`, `routes/Reset.tsx`, `routes/Invite.tsx`, `framework/access/account_flows.py`, `framework/mail.py` | **Accepted by the owner (2026-12-12)**, also for the same link in the HTML part (`<a href>` and visible text) — [DECISIONS.md](../../DECISIONS.md) D-ACCOUNT-4, D-MAIL-1 |
| Anonymous account routes: `POST /api/password-reset/request`, `POST /api/password-reset/confirm`, `POST /api/invitations/accept` (`auth: "login"`, `acl: "anonymous"`; [panel.md](panel.md#rate-limiting)). Guards: the Origin check and the listener limiter; the request route answers 202 for any name, counts 5 per hour per client address and per name, and only queues the name (no timing oracle); confirm and accept count a refused token as a failed authentication of the client address, with or without a session cookie. | `web/api.py`, `web/server.py`, `web/rate_limit.py` | Part of the model (SEC-12) |
| The client address for the limiter comes from `X-Agento-Client-Ip`, set by `proxy` from the connection address and sent with the static proxy secret. `web` trusts it only with that secret and only as an IP address; it proves the proxy, not an identity, and exempts nothing. A caller-sent copy is stripped by `strip_identity`. | `framework/docker/proxy/Caddyfile` (`client_ip`), `web/server.py` (`_client_ip`) | Part of the model (SEC-12) |
| An MCP session whose capability has no `job_id` (kind `mcp_interactive`, minted by `agent_view:prepare-run` or an operator) gets Outlook reads and actions that are not bound to a trigger. | `modules/outlook/toolbox/outlook.js` | Accepted for interactive `agento run` — [DECISIONS.md](../../DECISIONS.md) 2026-07-04; other callers are debt |
| `web` has no rate limit on the launch redeem (`POST /launch` on apps) or on `/internal/authz/app`, which `proxy` calls for each apps file request. Each request does a DB read for a caller that is not yet authenticated (SEC-12). Sign-in has an in-process throttle. The limiter now has a trusted client address (`X-Agento-Client-Ip`, row above), so a limit in `web` is possible. | `src/agento/web/api.py`, `src/agento/framework/docker/proxy/Caddyfile` | Debt — owner to decide: a limit in `proxy`, or a limit in `web` on the trusted client address |
| On Docker Desktop an agent container can open a TCP connection to MySQL through `host.docker.internal`, which Desktop forwards to host loopback, where MySQL is published. The network split does not close it; the runners hold no DB user, so MySQL authentication is the guard. On Linux the route fails (`docker/smoke/runner-net-smoke.sh`). | Docker Desktop host networking | Debt — DECISIONS.md 2026-10-09 Network split; the owner has not accepted it yet |
| An agent with the CI run tool (or push rights) runs its own code on a CI runner, with the runner's secrets; a secret printed into a log reaches it through the log tool. | `modules/bitbucket/toolbox/bitbucket.js`, `modules/github/toolbox/github.js` | Accepted (owner, 2026-12-28, [DECISIONS.md](../../DECISIONS.md) D-CI-1) |
| An empty `bitbucket/pipeline_allowlist` / `github/workflow_allowlist` allows every pipeline / workflow of an allow-listed repo (SEC-9 exception). | same | Accepted (owner, 2026-12-28, [DECISIONS.md](../../DECISIONS.md) D-CI-1) |
| An agent_view with `agent_run` enabled and another view in `subagent/allowed_agent_views` drives that view's tools with its own prompts: the child job runs with the target view's tools and config. Enabling the tool with the allow-list is the operator's consent. The parent, depth and caller view come from the capability row; an empty list grants only the caller's own view. | `modules/subagent/toolbox/agent.js` ([subagent.md](../modules/subagent.md)) | Debt — enforced by the operator grant; [DECISIONS.md](../../DECISIONS.md) 2026-10-21 D-SUBAGENT-1, the owner has not accepted it yet |
| The thread directory boundary is its random key plus one group. Every run is in `THREAD_GID` (19990), so a run that knows another thread's absolute path `/workspace/artifacts/_threads/<key>/` (for example from text an earlier turn wrote) can read its `shared/` and `downloads/` and write its `shared/`. The framework gives a run only its own thread's `./shared` link, and `_threads/` is `0711` (no listing); the key is 128 random bits. There is no per-thread group. | `framework/artifacts_dir.py` (`prepare_thread_dir`), `framework/runner/uids.py` (`THREAD_GID`) | Accepted — a random key is enough, [DECISIONS.md](../../DECISIONS.md) 2026-10-22 D-THREAD-2 (owner, S7) |
| After Outlook thread read is revoked (`outlook_list_thread` off), a job that was detached starts fresh with its own `./shared`, but a run that kept the old thread's absolute path (in its session, a file it wrote, a follow-up prompt) still opens that directory while it is there. | thread dirs under `/workspace/artifacts/_threads/` | Accepted — [DECISIONS.md](../../DECISIONS.md) 2026-10-22 D-THREAD-2 (owner, S7); bounded by the key: a run that never saw the path cannot find it |
| A sub-agent child that runs in view B joins its parent's thread in view A, so it reads and writes view A's thread directory (`./shared`, `downloads/`). | `modules/subagent/toolbox/agent.js`, `framework/threads.py` (`join_thread`) | Accepted — part of the operator's `subagent/allowed_agent_views` consent; [DECISIONS.md](../../DECISIONS.md) 2026-10-22 D-THREAD-2 (owner, S5) |
| With the `outlook` module disabled no observer checks the Outlook thread gate at claim, so a job that already waits in a mail conversation thread joins it, resumes its session and gets its `./shared`. | `modules/outlook/src/observers.py` (`outlook_thread_gate`) | Debt — owner decision pending, [outlook.md](../modules/outlook.md#reads-and-thread-actions-are-bound-to-the-triggering-message) |
| The toolbox's lenient `loadScopedDbOverrides` falls back to the global overrides when the scoped query fails, so a view-level `is_enabled = 0` can lose to a global `1` (SEC-9 asks to fail closed). The MCP session, the invoke path and the per-call re-check use the strict loaders; the lenient one is left in `registerTools` with no preloaded overrides and in the non-strict health registration. | `toolbox/config-loader.js` (`loadScopedDbOverrides`), `toolbox/health-registration.js` | Debt — owner decision pending (recorded at the owner's request) |
| The agent holds its own harness OAuth credential. | per-run HOME (for example `.claude/.credentials.json`), written from the encrypted `credential` row | Part of the model (SEC-1) |
| The agent holds an SSH key for git. | per-run HOME `.ssh/id_rsa`, written by `workspace_build` from the encrypted `agent_view/identity/ssh_private_key` | Accepted — the git push identity, [DECISIONS.md](../../DECISIONS.md) 2026-06-19 D-2 |

The sections below show the **target model**. Where the code differs today, the table above says so.

## Security Boundary

```
┌────────────────────────────────────┐
│  Agent (runner-<i>)                │
│                                    │
│  Has: workspace, tokens (OAuth),   │
│       an SSH signing socket (not   │
│       the key), modules (read-only)│
│                                    │
│  Does NOT have: secrets.env,       │
│  database passwords, API tokens    │
│  (except its own OAuth)            │
└───────────┬────────────────────────┘
            │ MCP over streamable HTTP (Claude + Codex) — capability only, no service creds
            ▼
┌────────────────────────────────────┐
│  Toolbox                           │
│                                    │
│  Has: secrets.env, JIRA_TOKEN,     │
│       all DB passwords, SMTP,      │
│       AGENTO_ENCRYPTION_KEY        │
│                                    │
│  Validates: read-only queries,     │
│  email whitelist, domain whitelist  │
└────────────────────────────────────┘
```

## The runner

Every agent CLI starts in a `runner-<i>` service ([runner.md](runner.md)). The runner has
no `env_file`, no `MYSQL_*` value, no encryption key and no database. `cron` (the worker)
holds those and starts no agent. The worker sends a run over a Unix socket. The runner
serves only a peer outside its own PID namespace, so an agent in the runner cannot ask it
for anything.

### What the runner split replaced

The same-uid stack in `cron` hid the store from an agent that ran beside the consumer. That
agent is gone, so the stack is removed (SEC-9: each guard, its invariant, and where the
invariant is enforced now).

| Removed guard | Invariant | Enforced now by |
|---|---|---|
| `drop.py` (root reads the store, drops to `agent` in-process) | a same-uid agent cannot read the DB password or the key | no agent runs in `cron` (`runner/test_spawn_guard.py`); the runner has neither (compose, `runner/test_runner_boundary.py`, `docker/test_compose_runner.py`) |
| `split-env.py` / `store_env.py` (store file apart from the public file) | the store never enters an agent-visible environment | the runner container never gets it; `cron` writes one root-only env file (`test_cron_container_privileges.py`) |
| `credential_store_env` strip | a spawned CLI never inherits the store | `cron` starts no CLI (`runner/test_spawn_guard.py`); the runner's environ has no store (`test_runner_boundary.py`) |
| `make_non_dumpable()` in every framework CLI | no same-uid peer can ptrace the consumer heap | no untrusted peer in `cron`; the runner server keeps the call (`test_process_hardening.py`) |
| SSH guard in the cron entrypoint | no ambient SSH key | kept: the runner starts through the same entrypoint after the guard (`test_runner_boundary.py`) |

## Database users

No container uses the migration user `cron_agent` at run time: only `setup:upgrade` does.
`cron` and `web` run as `agento_backend` (DML, no DDL). The toolbox runs as `agento_toolbox`,
with a grant on each table its SQL uses and no grant on `credential`, `execution*` or
`conversation_*`. On `job_event_outbox` it has INSERT only: `enqueueJob` announces each job it
inserts (`schedule_followup`, `agent_run`). For the `schedule_*` tools it has SELECT, INSERT and
UPDATE on `schedule` (no DELETE: a tool delete is a soft delete that `scheduler:tick` finalizes),
SELECT on `schedule_member` (the reach check) and INSERT on `schedule_audit`
([schedules.md](schedules.md)). The connector gateway sync runs in the toolbox, so the toolbox WRITES the sync result: SELECT and UPDATE
on `mcp_connector` (status, revision; it also reads the sealed secret headers, which only the toolbox holds),
SELECT, INSERT and UPDATE on `mcp_connector_tool`, `module_tool` and `tool_catalog`. It has no DELETE on them
(the backend deletes a connector) and SELECT on `schema_migration`, to check that `module_tool` is migrated.
`tests/integration/test_toolbox_least_privilege.py` runs the toolbox on the accounts that `apply_grants` makes.
`setup:upgrade` makes these grants again on each run
(`framework/db_grants.py`). MySQL publishes its port on host loopback only. See
[upgrade.md](../cli/upgrade.md#database-users).

## Toolbox East-West Authentication

Nothing reaches the toolbox anonymously. Every MCP session and every `/api` route carries a
**capability token**, and the toolbox derives the request's scope from that token — never from what
the caller says about itself.

**The claims are server-side.** The token is a random opaque string; the `toolbox_capability` table
stores only its SHA-256 hash, together with `kind`, `agent_view_id`, an optional `job_id`,
`expires_at` and `revoked_at`. On each request the toolbox hashes the presented token, looks the row
up, and uses **that row's** `agent_view_id` / `job_id`. A query string or request body may still
carry an `agent_view_id`, but it is only compared with the capability's scope — a mismatch is refused
(400), never honoured. So with the capability issued to its own run, an agent cannot select another
view — a guarantee rather than a hope. An agent that tries to take a *different* run's capability
off the shared workspace meets the per-run uid; see the co-tenant section below.

`POST /config-test` (a live credential probe, see [testers](../config/testers.md)) is guarded the
same way: an `internal_rest` capability, scope from the row. It is the one route that also accepts a
**viewless** `internal_rest` capability, which tests the default scope. The other route that
takes one is `/admin/*`, the store administration of the backend (`web` for the panel,
`cron` for `artifact:auth`); it takes
nothing else, so no agent capability reaches it. Every other guard refuses a viewless one. `run_id` on an MCP URL names an interactive run's desk directory only — it grants no scope, and
a `job_id` on the URL may only agree with the capability's job.

**Five kinds, each with the smallest privilege that works:**

| Kind | Holder | Reaches | TTL |
|------|--------|---------|-----|
| `mcp_job` | a consumer-run job | `/mcp`, `/sse`, `/messages`, invoke | the job's lifetime |
| `mcp_interactive` | one interactive `agento run` | `/mcp`, `/sse`, `/messages`, invoke | 12 h |
| `internal_rest` | Python publishers, channels, onboarding; viewless: the backend's store admin | `/api/*`, scoped `/health`, `/config-test`; viewless: `/config-test`, `/admin/*` | 120 s |
| `user_session` | the Web API, for a logged-in user | invoke only | `core/auth/capability_ttl`, single use |
| `miniapp` | the Web API, for a miniapp launch | invoke only | `core/auth/capability_ttl`, single use |

Invoke is `POST /internal/tools/{name}:invoke`. The two user kinds need a live source (session or
launch) on every call. The `web` module ships the `session` checker (E2) and the `miniapps` module
the `launch` checker (E6). A `miniapp` capability also carries a `tool_ceiling` — the launch's
allowed actions — and the app triple, which every `tool_invocation` row records
([../modules/miniapps.md](../modules/miniapps.md)). Every
tool call on every transport goes through one dispatcher that authorizes it per call and writes a
`tool_invocation` audit row — see [auth-context.md](auth-context.md).

`mcp_job` cannot be minted by hand ([`capability:mint`](../cli/capability.md) refuses it): its
lifetime is bound to the job's terminal transition, and a hand-minted one would outlive the code that
revokes it. The scoped `/health` diagnostic accepts `internal_rest` **only** — an MCP kind lives
inside the sandbox, and a diagnostic that reports backend reachability would be an infrastructure
oracle for the agent.

**Status codes:** `401` = no token. `403` = a token that is present but invalid, expired or revoked,
or a view the resolver cannot resolve. `503` = the scope resolver itself failed (a DB blip) — the
request is refused rather than widened to global scope.

**Revocation stops the next tool call on both transports.** Streamable HTTP re-verifies the
capability on every request. SSE is two halves: the `/sse` stream is verified once at connect (a
long-lived stream has no per-request hook), but `POST /messages` — the half that actually carries
the tool calls — is verified per request like `/mcp`. So a revoked token stops the next CALL either
way; what a revoke cannot do on SSE is tear down the open stream itself, which then delivers nothing
new. **Both halves are also bound to the session's own capability:** a session is owned by the
capability that opened it, and a different — even perfectly valid — capability driving it is `403`.
That matters because `/messages` addresses the session by a **query string** `sessionId`, a value
access logs keep; the id alone authorizes nothing.

An MCP client is configured with a bare URL and sends no headers of its own, so the `/messages`
endpoint the server advertises in its `endpoint` event carries `?cap=<capability>` — the same
credential the client used to open `/sse`, on the same channel, to the same client. The client posts
to that string verbatim. This is why the guard did not break the transport, and why `cap` must never
be echoed into a log line. Job capabilities are additionally revoked at every terminal transition (`SUCCESS`, retry
to `TODO`, `DEAD`, `pause_job`, and stale-job recovery), inside the same transaction that writes the
status — a failing revoke rolls the status back, leaving the job `RUNNING` for the recovery path.

**Where tokens come from.** The consumer mints one per job; `agent_view:prepare-run` mints one per
interactive run; both are injected into the run's own MCP config entry only, matched by origin **and**
path (`/mcp` or `/sse`), never by substring — an operator's third-party MCP server never receives it.
On `/mcp` the token goes in an `Authorization: Bearer` header and the URL stays unchanged; only an
`/sse` entry gets `?cap=`. Every token carries `allowed_transports` (`http` or `sse`), checked per
endpoint with no default, so an `["http"]` token is refused on `/sse` and `/messages`. For now
the toolbox still reads `?cap=` on `/mcp`, `/api`, `/config-test` and `/health` as well (until the
retirement rule applies); the invoke endpoint refuses it. See
[auth-context.md](auth-context.md).
Operators mint the other two kinds with [`capability:mint`](../cli/capability.md). A minted token is a
credential: stdout once, onward only through stdin or a mode-0600 file, never argv, a log, or shell
history. Any capability the framework persists from agent output is replaced with `cap=***` first.

**A co-tenant run on the same host: the per-run uid.** A run's token is written into that run's own
MCP config, inside its own run dir. A capability alone cannot stop a co-tenant that reads the file:
it authenticates as that co-tenant's view. So each run is also an OS identity: the root runner
server starts every run as its own uid from the runner's range, gives the run dir to that uid with
mode `2770` (the toolbox reaches it through the run's group), and gives it back to `agent` only after
every process of the uid is stopped ([runner.md](runner.md#per-run-uid)). Another run is "other" to
that dir and cannot read the token, the harness credential or the HOME, and cannot signal the run.

What is left:

- **Docker Desktop (macOS).** The host bind mount of `/workspace` shows every file as `root` and does
  not enforce modes, so there the runs work but are not kept apart. Use a Linux host (or a Linux
  volume) where views must not trust each other.
- **What `agent` makes world-readable** outside a run dir stays readable to every run, for example
  another view's workspace build (instructions and skills, no credential).
- A capability still bounds the window: a job token is revoked at the job's terminal transition, and
  every request is in the audit trail with the row it resolved through.

**Why not a shared secret, and why not segmentation alone** — see the 2026-08-23 entry in
[DECISIONS.md](../../DECISIONS.md).

## Direct MCP servers (removed)

The toolbox is the only MCP server of a run. The field `agent_view/mcp/servers` is gone, and the
native passthrough fields (`claude/settings`, `codex/config`, `pi/settings`) refuse `mcpServers` and
`mcp_servers` (`native_config` in `system.json`; the render step also strips them). Before the agent
starts, `refuse_direct_mcp_servers` asks the harness for the MCP servers of the written config that
are not the toolbox. A server, or a harness that cannot answer, stops the run (`direct MCP server
refused: <names>`, `direct MCP check missing: <harness>`). A remote MCP server is a **connector**
([mcp_gateway.md](../modules/mcp_gateway.md)): the toolbox holds its credential and calls it, so it has
a capability, the `is_enabled` gate, an audit row and a test stub. Stdio servers are not supported
(ROADMAP.md: Gateway stdio).

## How It Works

1. Agent calls MCP tool: `mysql_myapp_prod` with query `SELECT * FROM users LIMIT 5`
2. Toolbox receives the request (no service credentials in it — a capability token, the tool name and the query)
3. Toolbox resolves connection config from modules + core_config_data + ENV
4. Toolbox validates the query is read-only (`SELECT` only)
5. Toolbox executes the query using its own credentials
6. Toolbox returns results to the agent

## Why Two Languages

The Python/Node.js split is **intentional** — the language boundary IS the security boundary:

- **Python (cron):** Manages the job queue and sends each run to a runner, which starts the configured harness's CLI. Holds the **harness/provider** credentials (the `credential` pool, one scope per credential-requiring provider) and, because it is the process that reads and decrypts them, the database credentials plus `AGENTO_ENCRYPTION_KEY`. What it does not hold is the **tool** credentials the toolbox brokers (Jira, GitHub, the read-only MySQL tool adapters). No agent runs beside it: agents run in the runner ([The runner](#the-runner)). It holds the decrypted **SSH private key** in its own heap for the consumer process's lifetime (CPython cannot zeroize a `str`), as it already did for every provider credential, and sends it to the runner in memory for one run. The runner server is non-dumpable (`framework/process_hardening.py`).
- **Node.js (toolbox):** Holds the **tool** credential store (API tokens, the tool database user), executes database queries, manages the Jira API. Never runs LLM code, and no harness/provider credential passes through it.

You cannot accidentally `import secrets` in agent code because it's a different language, different container, different filesystem.

## Credential Flow

```
secrets.env (host filesystem) — holds only AGENTO_ENCRYPTION_KEY
    │
    ├──► cron and web containers (env_file in docker-compose) — the trusted backend (D-BACKEND-2)
    └──► toolbox container (env_file in docker-compose)
              │
              └── decrypts tool credentials (Jira, SMTP, DB logins, API tokens)
                  stored encrypted in core_config_data (MySQL)

CONFIG__* ENV overrides take precedence over core_config_data (plaintext)
```

## What the backend holds

`web` (the panel API) and `cron` (the worker) are one trusted backend (DECISIONS.md
D-BACKEND-1, D-BACKEND-2). The trust boundary is the runner, not the backend: the backend may
decrypt what it needs, and no keyholder service is planned. One image, the same `env_file`
with `AGENTO_ENCRYPTION_KEY`, and one DB user. The cost: a compromise of the browser-facing `web` process exposes the key and so the
plaintext credentials. `web` holds no upstream tool credential. It also holds the internal
proxy secret (volume `proxy-internal`), which authenticates `forward_auth`. It stores only
SHA-256 hashes of session tokens, launch tokens and exchange codes. For each panel tool call it
mints one single-use `user_session` capability and sends it to the toolbox; the raw token is never
persisted or logged. See [panel.md](panel.md).

A requester link (DECISIONS.md D-IDENTITY-1) gives a panel user reader rights on a channel
conversation (read, unblock), never a credential or a tool.

`web` answers two routes with no session: `POST /api/session` (sign-in) and
`GET /api/panel/bootstrap`. The second one returns only the instance language tag, the texts of
the sign-in screen (`i18n.LOGIN_KEYS`) in that language, and a version hash of those texts alone
(not of the full catalog). It returns no module name, no user data
and no other config value, and the full catalog (`GET /api/panel/i18n/<tag>`) needs a session.
Both use the `auth="login"` exemption, which only `api.ROUTES` can set
([panel.md](panel.md#languages)).

**From a panel session to a bearer (SEC-7).** Five paths turn a session into something that outlives or
acts without it. A password reset, a CLI password change, a rename, a role change and a deactivation end all the
sessions and all the launches of the account. One exception: a self-service password change (profile page)
keeps the current panel session and ends every other session and all launches, because a launch is not tied to
the session that made it. Two paths are re-checked at the moment of use:

| Path | Check |
|---|---|
| Miniapp launch or preview | `create_launch(session_id=)` needs the request's session live under the user lock (`accounts.require_live_session`) |
| `user_session` capability mint (`web/toolbox_client.py`) | needs an unrevoked, unexpired session of the same user |
| Miniapp action capability | no change: single use, and the toolbox `launch` checker re-checks the launch, `view`, approval and grants per call |
| Launch redeem and `authorize_files` | no change: the exchange code is single use, and every file request re-checks the live launch |
| Share (`artifact:auth`) | no change: only the operator CLI makes one, and the password is shown once and never read back |

The panel in the browser (E8) holds no credential either: the session cookie is `HttpOnly`, the
CSRF token lives only in a JavaScript closure (never storage, a URL or a log), and the panel never
receives a capability or a bearer — the miniapp bridge relays only `{status, body}` of an action.
The panel and miniapp kit files are static and hold no data. See
[../development/frontend.md](../development/frontend.md).

**Re-login from the panel.** The path is browser → `web` → DB → `cron` → runner: `web`
only writes a `credential_login` row; the `credential:web-login` worker in `cron` runs the
vendor CLI in a runner, in a PTY with a temp `HOME` and a minimal environment (no
`AGENTO_ENCRYPTION_KEY`, no `MYSQL_PASSWORD`), and encrypts the new payload into the
`credential` row as `credential:register` does. A Claude login needs a code pasted from the
browser: `web` encrypts it with `AGENTO_ENCRYPTION_KEY` and stores only the encrypted bytes.
The worker decrypts and clears it when it reads it, and on every terminal write. The temp
`HOME` is removed. The panel reads only the URL, the user code, the status and an error
code — never the payload, the pasted code or the CLI output. See DECISIONS.md 2026-10-09
(D-BACKEND-1).

## What the Agent CAN Access

- Its own OAuth credential (Claude/Codex/Pi) — written into its per-run HOME from the encrypted `credential` row
- An `SSH_AUTH_SOCK` pointing at a per-run `ssh-agent` that dies with the run (measured 2 ms after it
  when probed, ≤10 s worst case) —
  a signing capability for git, **not** the key itself
- MCP tools — through toolbox, which validates and executes requests; a remote MCP server is a
  connector, called by the toolbox ([Direct MCP servers](#direct-mcp-servers-removed))
- Filesystem — workspace/, modules/ (read-only)

## What the Agent CANNOT Access, by Mount

The `versioned_artifacts` store (`storage/versioned-artifacts/` → `/srv/versioned-artifacts`) is
mounted into the **toolbox only**, so the agent container cannot reach it at all. The agent does
have `git` — it commits its own workspace with it, see
[identity.md](../config/identity.md) — and that is beside the point: the store is not
there to operate on, and no generic `git` operation on it is ever exposed to the agent
(PRD §32). Versioned file trees are therefore reachable only through the opt-in
`versioned_artifact_*` tools, each additionally bounded to the artifacts that scope may use —
the artifacts it created itself plus its `allowed_artifacts` grant. Creation is one of
those tools: the agent owns the whole lifecycle, and what is withheld from it is the host
*path*, not the operation. `versioned_artifact_init` names a code and nothing else, and only
an agent creates an artifact: there is no host-directory import (O-3). The backend administers
the store (list, history, make current, delete, share auth) through the toolbox `/admin`
endpoint only: `web` for the panel artifact API, `cron` for `artifact:auth`. The share
password is kept only as a one-way hash, so no service can read it back (O-4). Note that the `agent_view_id` those
per-scope gates read is asserted by the caller, so they scope cooperating views rather than
authorize them; see ROADMAP.md.

The published half of that volume (`storage/versioned-artifacts/published`) is mounted
read-only into one more container, `artifacts`, which serves it over HTTP. That container
declares no `networks:` key, so Compose leaves it on the project `default` network, which
it shares with `proxy` alone, while every other service names `db-net`, `exec-net` or
`web-net` — the agent cannot resolve its name, let alone read an artifact it was never
granted. It publishes no host port; `proxy` is the only route to its files. Putting
it on `exec-net` "for consistency" would make every artifact readable by every agent in
every agent_view over plain HTTP, with the `allowed_artifacts` allowlist bypassed and no
audit row written. It also holds no `env_file:` and no `environment:`, so the second
container touching artifact content still holds no secret.

The agent still edits with ordinary file tools, on a **copy**: `create_draft` and
`materialize` write the tree onto the agent's own workspace (its *desk*, under
`/workspace/artifacts/…`) and `save_version` copies it back. So the trust boundary is the
copy, not a shared mount — the store keeps the limits, the allowlist, the locking and the
audit trail, and the desk holds nothing the agent could not already read.

## The SSH Key Exception

Git-over-SSH is the one place where the agent side handles a credential. How it is confined:

- The key is **never a filesystem object** — not on the shared `/workspace` mount, not in `/tmp`. It
  travels config → the cron process's memory → the wrapper's environment → an inherited file
  descriptor → `ssh-add`.
- The wrapper starts a **per-run `ssh-agent`**, scrubs the key from the environment with `env -u`, and
  `exec`s the agent command with `SSH_AUTH_SOCK` as its only secret-bearing capability — the
  non-secret `GIT_SSH_COMMAND`, `AGENTO_SSH_TTL` and `SSH_AGENT_PID` stay set. The agent can sign;
  it cannot read the key.
- If the key cannot be delivered safely the wrapper **drops** it — it never falls back to a file.

What this does **not** give you: each run has its own uid (see the co-tenant row), but a process in the
same run is not barred from the wrapper's pre-`exec` environ, the inherited descriptor or the live agent
socket. (The runner server's heap **is** barred — see `framework/process_hardening.py`. The consumer
has no agent beside it.)
This is a large reduction in exposure, **not** an
authorization boundary between agent_views. The complete channel list with lifetimes, the waiver, and
the tracked follow-up (per-view OS uids) are in [DECISIONS.md](../../DECISIONS.md) (D-SSH-1).
