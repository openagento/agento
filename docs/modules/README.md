# Modules

A module is a self-contained package — like a Magento module in `app/code/`. One module = one integration = complete package.

## Directory Structure

```
modules/
  my-ecommerce/
    module.json       # Manifest: metadata, tools, field schemas
    config.json       # Default config values (non-secret)
    di.json           # Capability bindings: channels, job_types, workflows, commands
    system.json       # Config field schemas with types and labels
    events.json       # Event observer declarations
    acl.json          # Admin panel leaves and scoped operations (optional)
    i18n.json         # Panel languages and message catalogs (optional)
    data_patch.json   # Data patch declarations
    cron.json         # Cron job declarations
    sql/              # Schema migrations
    src/              # Python code (channels, workflows, commands, observers)
    knowledge/        # Documentation for the AI agent
      README.md       # System overview
      DB_SCHEMA.md    # Database docs
      incidents.md    # Past incidents
    prompts/          # Diagnostic methodologies
    skills/           # Agent capabilities
  _example/           # Example module (shipped with repo, not loaded)
```

## What Each Part Does

| Directory | Purpose | Used By |
|-----------|---------|---------|
| `module.json` | Tool definitions with field schemas | Toolbox (registers MCP tools) |
| `di.json` | Channel, workflow, runtime, onboarding class bindings; `mail_templates` (the account mail layout, [account-mail.md](../development/account-mail.md)) | Bootstrap (populates registries), `web` (mail layout) |
| `system.json` | Config field schemas with types and labels | Config resolver (3-level fallback) |
| `events.json` | Event observer declarations | Bootstrap (wires observers) |
| `acl.json` | Admin panel leaves and scoped operations (see below) | `web` (route `acl`), role grants, `module:validate` |
| `i18n.json` | Panel languages, the module's message catalogs, packs and overrides ([i18n.md](../development/i18n.md)) | `web` (the catalog routes), `module:validate` |
| `config.json` | Non-secret default values (hosts, ports, DB names) | Toolbox (config fallback) |
| `data_patch.json` | Data patch declarations (seeding, transforms) | Setup (`setup:upgrade`) |
| `cron.json` | Cron job declarations (scheduled CLI commands) | Setup (`setup:upgrade`) |
| `sql/` | Schema migrations (numbered SQL files) | Setup (`setup:upgrade`) |
| `knowledge/` | System documentation for the AI agent | Agent (reads during tasks) |
| `prompts/` | Step-by-step diagnostic methodologies | Agent (follows during diagnosis) |
| `skills/` | Reusable task templates | Agent (executes on request) |

### `acl.json`

The Magento `etc/acl.xml`. Optional. It declares the panel leaves (`screens`) and the scoped
operations (`operations`) of the module. Every id starts with the module name (here a module `reports`):

```json
{
  "screens": [{"title": "Reports", "leaves": [
    {"id": "reports", "title": "View"},
    {"id": "reports.export", "title": "Export"}
  ]}],
  "operations": [{"id": "reports.run", "title": "Run a report in the view"}]
}
```

- An id is the module name, or the module name and `.<name>` parts (`[a-z_]`). An id is unique
  across the framework file (`src/agento/framework/access/acl.json`) and every module.
- A **leaf** is a global grant. A role tree in the panel shows each screen with its leaves.
  A route in `di.json` `routes[]` names the leaf it needs in `acl` (see
  [panel](../architecture/panel.md#acl-resources-acljson)). A route may name its own leaves, core
  leaves, or the leaves of a module in its `sequence`; or `"self"` for a route that every signed-in
  user may call (the handler scopes the rows).
- An **operation** is a grant in one workspace or agent_view, which a handler checks
  with `accounts.has_operation(conn, role, operation, workspace_id, agent_view_id)`.
- When the module is disabled, its leaves and operations leave the registry. Role grants of them
  stay in the DB.
- `module:validate` checks the shape, the id prefix, unique ids and each route `acl`.

## Module Loading

Toolbox reads `module.json` + `config.json` directly from `/modules/` (mounted read-only in Docker).

Agent reads module content from per-agent_view workspace builds (`workspace/build/`), materialized by `workspace:build`. Each module's `workspace/` directory is compiled into `build/{ws}/{av}/modules/{name}/`.

## Quick Start

```bash
bin/agento make:module my-system --tool mysql:mysql_my_prod:"My Production DB"
# Omit the value → agento prompts, paste, Ctrl+D. Keeps the secret out of bash history.
bin/agento config:set my_system/tools/mysql_my_prod/pass
```

## Further Reading

- [module.json format](module-json.md)
- [config.json format](config-json.md)
- [Creating a module step-by-step](creating-a-module.md)

### Bundled harness modules

- [The `claude` harness](claude.md) — Claude Code, with the `claude/settings` passthrough
- [The `codex` harness](codex.md) — OpenAI Codex, with the `codex/config` passthrough
- [The `pi` harness](pi.md) — Pi, with the `pi/settings` passthrough

### Bundled channel modules

- [Jira channel](jira.md) — Jira Cloud work, periodic tasks, and session continuity per issue (`jira/resume_session`)
- [Outlook / Microsoft 365 email channel](outlook.md) — DMARC-gated, allow-listed inbound email channel
- [Bitbucket Cloud PR-review channel](bitbucket.md) — watches an agent's open PRs and queues review work
- [GitHub PR-review channel](github.md) — watches an agent's open GitHub PRs and queues review work
- [Miniapps](miniapps.md) — run an approved versioned artifact version as a panel-launched app with a fixed action set
- [Versioned artifacts](versioned-artifacts.md) — drafts, immutable versions, and an atomic current pointer for file trees
- [Web](web.md) — panel launch limit and the toolbox `session` auth source
- [Admin](admin.md) — panel display settings: date format and time zone
- [Conversation](conversation.md) — chat threads, message history, executions and the event log
- [MCP gateway](mcp_gateway.md) — connectors: remote MCP servers whose tools become normal Agento tools (data and sync)
- [Subagent](subagent.md) — delegate a task to an agent_view as a child job (`agent_run` / `agent_result`, opt-in)
- [Scheduler](scheduler.md) — editable RRULE schedules: per-schedule rights, shares, Run now, a conversation per schedule, `schedule_*` tools (opt-in)

### Bundled harness modules

- [Claude](claude.md) — Claude Code harness: final answer and live timeline fragments
- [Codex](codex.md) — OpenAI Codex harness: final answer and live timeline fragments
- [Pi](pi.md) — Pi harness with OpenRouter and Ollama providers
