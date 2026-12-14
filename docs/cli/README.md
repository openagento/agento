# CLI Reference

`agento` is the main CLI (like Magento's `bin/magento`). Install via `uv tool install agento-core`.

## Command Reference

| Command | Description |
|---------|-------------|
| **Project Lifecycle** | |
| `doctor` | Check system prerequisites ([details](doctor.md)) |
| `install` | Install a new project — interactive wizard ([details](install.md)) |
| `upgrade [--version X.Y.Z]` | Upgrade Docker images to match CLI version ([details](upgrade.md)) |
| `up` | Start Docker Compose runtime |
| `down` | Stop Docker Compose runtime |
| `logs [service]` | Show container logs |
| `run <agent_view_code> [--harness H] [--model M] [--credential ID] [--test JSON] [--stub-tools LABEL]… [prompt]` | Run the configured agent CLI — interactive without a prompt, headless with one. The options pin this run only; no config is changed. `--test`: a test run, the JSON lists the tools to stub or run; `--stub-tools`: also stub every tool with this label ([details](run.md)) |
| **Setup** | |
| `setup:upgrade [--dry-run] [--skip-onboarding]` | Apply migrations, data patches, run onboarding ([onboarding details](onboarding.md)) |
| **Modules** | |
| `make:module <name>` (`ma:mo`) | Scaffold a new user module in `app/code/` ([details](modules.md)) |
| `module:list` | List installed modules |
| `module:enable <name>` | Enable a module |
| `module:disable <name>` | Disable a module |
| `module:validate [name]` | Validate module structure |
| **Config** | |
| `config:set <path> <value> [--scope=S] [--scope-id=N]` | Set config override in DB ([details](config.md)) |
| `config:get <path\|module>` | Get config value (exact path or module tree view) |
| `config:list [prefix]` | List config values (all scopes) |
| `config:remove <path> [--scope=S] [--scope-id=N]` | Remove config override from DB |
| `config:test <path> \| --all [--agent-view CODE]` | Test a field's live credential or connection — four states, exit 1 on failure ([details](config.md#configtest)) |
| **Credentials** (LRU pool per scope — no sticky primary) | |
| `credential:register <scope> <label>` | Register OAuth credential interactively ([details](credentials.md)) |
| `credential:register <scope> <label> --with-api-key` | Register API-key credential; secret read from stdin/getpass ([details](credentials.md)) |
| `credential:register <scope> <label> --with-access-token` | Register access-token; JWT read from stdin/getpass ([details](credentials.md)) |
| `credential:set-priority <id> <priority>` | Set pool selection priority (lower wins) |
| `credential:list [--all]` | List credentials with type, priority, status (+ `auto`/`operator` provenance), last_used, expires_at, refresh-lease holder |
| `credential:refresh <id>` | Re-authenticate credential (clears status=error) |
| `credential:mark-error <id> "<msg>"` | Quarantine a credential (status=error) |
| `credential:reset <id>` | Clear error status without re-auth |
| `credential:deregister <id>` | Disable credential |
| `credential:usage` | Show credential usage (incl. credential-less runs by `(harness, provider)`) |
| `credential:limits` | Fetch each credential's vendor usage limits into `credential.limits` (cron, every minute) |
| `credential:web-login` | Run panel re-logins in a PTY (cron, every minute) |
| **Ingress** | |
| `ingress:bind <type> <value> <agent_view> [--priority N]` | Bind inbound identity to agent_view. For regex identity types (e.g. `outlook_sender`), `<value>` is a case-insensitive `fullmatch` regex and `--priority` selects the winner (higher wins; ties between different views are ambiguous). |
| `ingress:list [--type <type>] [--json]` | List all identity bindings |
| `ingress:unbind <type> <value>` | Remove identity binding |
| **Agent view identity** | |
| `agent_view:identity:show <code>` | Show the stored SSH identity (public key + fingerprint; never the private key) |
| `agent_view:identity:check <code>` | Verify the stored SSH private key parses and pairs with the stored public key (never prints the key) |
| **Tools** | |
| `connector:add\|list\|update\|delete\|test\|sync\|enable\|disable` | Manage MCP connectors ([details](connector.md)) |
| `tool:list [--agent-view <code>]` | List registered tools with enabled/disabled status ([details](tools.md)) |
| `tool:enable <name> [--agent-view <code>]` | Enable a tool at given scope ([details](tools.md)) |
| `tool:disable <name> [--agent-view <code>]` | Disable a tool at given scope ([details](tools.md)) |
| `tool:sync-catalog` | Sync the tool catalog from the enabled module manifests ([details](tools.md#toolsync-catalog)) |
| **Skills** | |
| `skill:sync` | Scan skills from disk and sync to registry ([details](skills.md)) |
| `skill:list [--agent-view <code>]` | List registered skills with status ([details](skills.md)) |
| `skill:enable <name> [--agent-view <code>]` | Enable a skill at given scope ([details](skills.md)) |
| `skill:disable <name> [--agent-view <code>]` | Disable a skill at given scope ([details](skills.md)) |
| **Workspace** | |
| `workspace:build --agent-view <code> \| --all` | Build materialized workspace ([details](workspace-build.md)) |
| `workspace:build-status [--agent-view <code>]` | Show workspace build history ([details](workspace-build.md)) |
| `workspace:ssh-purge [--dry-run]` | **Deprecated (removal in v0.17+)** — delete SSH private keys left on disk by older versions ([details](workspace-build.md#workspacessh-purge)) |
| **Versioned artifacts** | |
| `artifact:auth <artifact_code> [--user <u>] [--pass-stdin] [--disable]` | Set, rotate or disable an artifact's HTTP Basic auth. The password goes to the terminal only. No tool equivalent. List, history, make current and delete are in the panel ([details](artifact-auth.md)) |
| **Admin** | |
| `admin` | Launch interactive TUI dashboard (deprecated: use the admin panel; [details](admin.md)) |
| `config:schema [module] [--json]` | Show config field definitions from system.json |
| `config:resolve <module> [--scope=S] [--scope-id=N] [--json]` | Resolve effective config values with source info |
| **Panel users, roles and grants** | |
| `mail:preview <invite\|reset> [--locale TAG] [--format html\|text\|eml]` (`ma:pr`) | Print an account mail with a fake link; reads files only ([details](mail.md)) |
| `user:create <username> [--role R]` | Create a panel user; password from a prompt or stdin, never argv ([details](user.md)) |
| `user:list` / `user:set-role <u> <role>` / `user:activate <u>` / `user:deactivate <u>` / `user:password <u>` / `user:rename <old> <new>` | Manage panel users; a role change or deactivation ends their sessions and launches ([details](user.md)) |
| `user:map <u> <key>` / `user:unmap <u> <key>` / `user:link-requesters (--days N \| --user U \| --pending)` | Link channel requesters to panel users, and relink past jobs ([details](user.md#requester-links)) |
| `role:list` / `role:create <code> --label L` / `role:delete <code>` | List, create or delete panel roles; `admin` and `user` are built in ([details](role.md)) |
| `grant:add --role R (--tool T \| --operation O) (--workspace C \| --agent-view C)` | Grant a role a tool or `artifact.launch` in one scope ([details](grant.md)) |
| `grant:list [--role R]` / `grant:remove <id>` | List or remove grants; removal ends that role's launches in the scope ([details](grant.md)) |
| **Capabilities** | |
| `capability:mint --kind K --agent-view C [--transport T] [--ttl N]` | Mint a toolbox capability token; prints it on stdout ([details](capability.md)) |
| `capability:revoke` | Revoke a capability — reads the raw token from **stdin** ([details](capability.md)) |
| **Jobs** | |
| `job:list [--status S] [--source SRC] [--agent-view C] [--limit N]` | List recent jobs; surfaces failed/dead jobs with their error ([details](job-pause-resume.md)) |
| `job:pause <job_id>` | Pause a running job (SIGTERM, keep session) ([details](job-pause-resume.md)) |
| `job:resume <job_id>` | Resume a paused job (re-queue for consumer) ([details](job-pause-resume.md)) |
| `job:set-runtime <job_id> [--harness H] [--model M] [--clear] [--test JSON]` | Pin (or clear) a queued job's harness/model, or make it a test run; TODO jobs only ([details](job-runtime.md)) |
| `scheduler:tick` (`sc:ti`) | Fire due schedules and finalize deleted ones. Framework cron, every minute; safe to run by hand — a second tick that finds one running does nothing ([details](../architecture/schedules.md#the-tick)) |
| `scheduler:sweep-uploads` (`sc:su`) | Remove staged schedule files that no schedule and no open run names. The `scheduler` module's cron, hourly; safe to run by hand ([details](../modules/scheduler.md#files-on-a-schedule)) |
| **Conversations** (the `conversation` module; all three are cron passes an operator can also run by hand) | |
| `conversation:sweep` (`co:sw`) | Finish stranded submissions and reconcile finished jobs ([details](../modules/conversation.md)) |
| `conversation:relay` (`co:rel`) | Relay framework job events into conversation threads, and prune the relayed rows. One run passes every second for 55 s. ONE process by contract: a second would invert a thread's event order, so a run that finds the `conversation_relay` lock held exits at once ([details](../modules/conversation.md#the-outbox-relay)) |
| `conversation:backfill` (`co:ba`) | Import finished jobs that have no conversation run into their conversations: `--source`, `--agent-view`, `--since`, `--limit`, `--dry-run` ([details](../modules/conversation.md#backfill)) |
| `conversation:retention` (`co:ret`) | Prune conversation events, auto-archive idle threads, delete archived ones, sweep executions no thread owns — in that order ([details](../modules/conversation.md)) |
| **Operations** | |
| `consumer` | Start job consumer loop |
| `artifacts:prune` (`ar:pr`) | Remove run dirs and thread dirs of jobs that ended more than `core/artifacts/retention_days` ago; `--dry-run`, `--print`, `--days` ([details](artifacts-prune.md)) |
| `limits:prune` (`li:pr`) | Delete expired rate-limit buckets |
| `outbox:prune` (`ou:pr`) | Delete job-event outbox rows and closed defer stretches past `core/outbox/retention_days` |
| `jira:periodic:sync` | Sync Jira recurring tasks into the `schedule` table (`jira_periodic` rows; `scheduler:tick` fires them) |
| `jira:periodic:configure [--check] [--project K]... [K ...]` | Create/verify the periodic status + Frequency field and sync its options from `frequency_map` across projects (setup command; uses the Jira admin token — `jira/jira_admin_token` paired with `jira/jira_admin_user`, falling back to `jira/jira_user`). Project keys may be given positionally or via `--project`. `--check` = read-only report, exit 1 on any inconsistency or if it could not be verified |
| `publish <kind> [--agent-view C]` | Publish a job (jira-cron, jira-todo, jira-mention). Publishing is **per-view**: a deployment with no active agent_view fails with an actionable message instead of publishing on global config |
| `bitbucket:publish-comments [--agent-view C] [--top N]` | Sweep open PRs for unanswered reviewer feedback ([details](../modules/bitbucket.md)) |
| `bitbucket:publish-changes [--agent-view C] [--top N]` | Detect reviewer "changes requested" on open PRs (fast lane) ([details](../modules/bitbucket.md)) |
| `github:publish-comments [--agent-view C] [--top N]` | Sweep open PRs for unanswered reviewer feedback ([details](../modules/github.md)) |
| `github:publish-changes [--agent-view C] [--top N]` | Detect an outstanding reviewer "changes requested" on open PRs (fast lane) ([details](../modules/github.md)) |
| `exec:todo [key]` | Execute next TODO task |
| `replay <job_id>` | Replay a completed job. **Refuses** a job whose `agent_view_id` is NULL (pre-0.15 rows and stubs): the harness's own config — and therefore the exact command — cannot be resolved for it, and a replay that silently differs from the run it claims to reproduce is worse than none |
| `exec:todo [key] [--agent-view C]` | Execute next TODO task. `--agent-view` names the acting view; it is **required** when more than one active view exists, and there is no global fallback ([details](../architecture/zero-trust.md)) |
| `replay <job_id>` | Replay a completed job |
| `e2e [--credential ID] [--harness H] [--model M] [--agent-view C] [--keep]` | Push one real test job through the consumer (real LLM call). `--harness`/`--model` pin the job's runtime ([job-runtime.md](job-runtime.md)); no config is changed. The command claims only the job it inserted, and the job is parked so a running consumer never takes it. The run claims only the credential under test; the rest of the pool is not touched. With `--agent-view C` the job runs as that agent_view — its harness, workspace build and toolbox — and two more checks run: `toolbox_mcp_connected = 1` and `toolbox_mcp_calls` set. Those columns are written by the `app_monitor` module, so it must be enabled; without the option the job is a `blank` job with no toolbox and the extra checks do not run. The credential comes from the pool of the job's effective harness/provider, as the consumer selects it; a `--credential` from another scope is rejected |

## How It Works

`agento` is a Python console_script installed via `uv tool install agento-core`. Standalone commands (doctor, install, upgrade, up/down/logs) work without a database. Runtime commands (consumer, config, token) require MySQL.

For development convenience, `bin/agento` delegates to `uv run agento`.

Source: [src/agento/framework/cli/](../../src/agento/framework/cli/)
