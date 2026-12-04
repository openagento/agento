# module.json

Module manifest — declares metadata, tools, and field schemas. Read by Toolbox at startup.

## Full Schema

```json
{
  "name": "my-ecommerce",
  "version": "1.0.0",
  "description": "My e-commerce platform",
  "repo": "git@github.com:org/my-ecommerce.git",
  "tools": [
    {
      "type": "mysql",
      "name": "mysql_ecom_prod",
      "description": "Production MySQL (read-only). Tables: orders, products, customers.",
      "fields": {
        "host":     {"type": "string",  "label": "Host"},
        "port":     {"type": "integer", "label": "Port", "default": 3306},
        "user":     {"type": "string",  "label": "User"},
        "pass":     {"type": "obscure", "label": "Password"},
        "database": {"type": "string",  "label": "Database"}
      }
    }
  ],
  "log_servers": [
    {
      "name": "app-server",
      "host": "log_reader@app.example.com",
      "apps": ["my-ecommerce", "redis"]
    }
  ]
}
```

## Fields

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Module identifier (used in config paths, directory name) |
| `version` | No | Semantic version |
| `description` | Yes | Human-readable description (shown in `module:list`) |
| `sequence` | No | Array of module names this module depends on (Magento `<sequence>`). Dependencies load first. Default: `[]` |
| `order` | No | Integer sort position within same dependency tier — lower loads earlier. Default: `1000` |
| `repo` | No | Git repository URL for source code access |
| `tools` | No | Array of tool definitions |
| `dynamic_tools` | No | `true` lets the module add tools at run time with `module_tool` rows (the framework reads them fresh, only while the module is enabled). A row is available only after the tool catalog approves its live `contract_hash`; until then it is a declaration only. The native tools plus the rows are at most 1000 (the test policy's stub limit). A manifest tool name must not contain `__`. A row `<c>__<t>` must have `requires` = `<c>`, and a `module_tool` master row `<c>` (no `__`) of the same module must exist; a native master or another connector's master does not count. The `contract_hash` must be 40 hex characters; else the row is skipped. A row named like a manifest tool blocks its whole connector group (that master row and the rows whose `requires` equals its name; `gw___search` requires `gw_`, so a native `gw` does not block it), and the manifest tool stays off until the row is deleted, also while the module is disabled. Default: `false` |
| `log_servers` | No | SSH log servers for the AI agent |

## Tool Definition

| Field | Description |
|-------|-------------|
| `type` | Adapter type: `mysql`, `mssql`, `opensearch` |
| `name` | Globally unique tool name (registered as MCP tool) |
| `description` | Shown to the AI agent — include table names, data types |
| `fields` | Config field schemas (see below) |

### Tool names

A `module.json` tool name must not contain `__`. Only a connector tool (a `module_tool` row) has
`__`, in the form `<connector>__<tool>`. This is a compatibility break (DECISIONS.md
D-MCP-GW-NAMES-1): a manifest tool such as `a__b` makes `module:validate` and `setup:upgrade` stop,
and the toolbox does not register it.

To upgrade a module that has such a tool:

1. Rename the tool in `module.json` and in its `register()` code, for example `a__b` to `a_b`.
2. Copy each `tools/a__b/is_enabled` value to the new name at each scope where it is set
   (`config:set tools/a_b/is_enabled <value>`, with the same `--scope`). The old key does not
   enable the new name.
3. Change each prompt, skill and test policy that names the old tool.
4. Run `bin/agento module:validate`, then `bin/agento setup:upgrade`.

Two tool names must also not share an enablement key. The key folds case and `-` to `_`, so `a-b`
and `a_b` (or `GW` and `gw`) are one key. If an enabled module declares two such names,
`module:validate` and `setup:upgrade` stop before any DB change. Rename one of the two tools and
copy its `is_enabled` values, as in steps 1 to 3.

## Field Types

| Type | Description | Encrypted in DB? |
|------|-------------|-------------------|
| `string` | Plain text value | No |
| `integer` | Numeric value | No |
| `obscure` | Sensitive value (password, token) | Yes (AES-256-CBC) |

Fields with `"default"` are used as the lowest-priority fallback if no ENV, DB, or config.json value exists.

## Companion Files

Magento-style separation — each concern has its own JSON file:

| File | Purpose | Magento Equivalent |
|------|---------|-------------------|
| `di.json` | Channel, workflow, runtime class bindings | `di.xml` |
| `system.json` | Config field schemas with types and labels | `system.xml` |
| `events.json` | Event observer declarations | `events.xml` |
| `config.json` | Default config values (non-secret) | `config.xml` |
| `data_patch.json` | Data patch declarations (seeding, data transforms) | `DataPatchInterface` |
| `cron.json` | Cron job declarations (scheduled CLI commands) | `crontab.xml` |
| `sql/*.sql` | Schema migrations (numbered, sequential) | `db_schema.xml` / setup scripts |

### toolbox/ directory

JS files in `toolbox/` are auto-discovered by the Toolbox container at startup. Each file must export `register(server, context)`. The `context` provides `{ app, log, db, playwright }`.

```
my-module/
  toolbox/
    my-tool.js      # exports register(server, context) — auto-discovered
    api.js           # REST API routes — also auto-discovered
```

See [src/agento/modules/jira/toolbox/](../../src/agento/modules/jira/toolbox/) for a complete example with MCP tools and REST routes.

### di.json

Registers capabilities your module provides — channels, workflows, agent harnesses, CLI commands. Bootstrap reads this and populates the corresponding registries.

```json
{
  "channels": [
    {"name": "jira", "class": "src.channel.JiraChannel"}
  ],
  "workflows": [
    {"type": "cron", "class": "src.workflows.cron.CronWorkflow"},
    {"type": "todo", "class": "src.workflows.todo.TodoWorkflow"}
  ],
  "agent_harnesses": [
    {
      "id": "claude",
      "label": "Claude Code",
      "class": "src.adapter.ClaudeHarnessAdapter",
      "default_provider": "anthropic",
      "providers": [
        {
          "id": "anthropic",
          "label": "Anthropic",
          "credential_required": true,
          "registration_modes": ["interactive_oauth", "api_key"],
          "credential_scope": "claude"
        }
      ],
      "capabilities": {"interactive": true, "resume": true, "transcripts": true},
      "sandbox_package": {
        "manager": "npm",
        "package": "@anthropic-ai/claude-code",
        "binary": "claude",
        "version_env_key": "CLAUDE_CODE_VERSION",
        "default_range": "2.1.165"
      }
    }
  ],
  "commands": [
    {"name": "sync", "class": "src.commands.sync.SyncCommand"},
    {"name": "publish", "class": "src.commands.publish.PublishCommand"}
  ],
  "regex_identity_types": ["outlook_sender"]
}
```

Each section is optional — include only what your module provides. The `onboarding` key is a single class path string (not an array), since a module has at most one onboarding flow.

| Section | Key Fields | Registry |
|---------|-----------|----------|
| `channels` | `name`, `class` | Channel registry — `get_channel(name)` |
| `workflows` | `type`, `class` | Workflow registry — `get_workflow_class(AgentType)` |
| `agent_harnesses` | `id`, `class`, `default_provider`, `providers[]`, optional `capabilities` / `sandbox_package` | Harness registry — one entry replaces the former `runtimes`, `config_writers`, `cli_invokers`, `auth_strategies`, `transcript_readers` and `sandbox_packages` sections. See [harness-contract.md](../architecture/harness-contract.md) |
| `commands` | `name`, `class` | CLI command registry — adds `bin/agento <name>` subcommand |
| `onboarding` | (single class path string) | Onboarding registry — interactive setup during `setup:upgrade` |
| `regex_identity_types` | (array of identity-type strings) | Regex-identity-type registry — `is_regex_identity_type(type)` |
| `schedule_sources` | `name`, `class` | Schedule source registry — `get_source(name)`. See [schedules.md](../architecture/schedules.md#sources) |
| `dynamic_tool_gates` | `class` | A module with `dynamic_tools` gives the rule that makes its `module_tool` rows available: `accepted(conn, rows) -> set[str]`. `declared_tools()` marks a row not registrable unless it is accepted (the Python twin of the toolbox `dynamicToolGate`). A gate that fails accepts none. |
| `upgrade_checks` | `name`, `class` | Read-only checks that `setup:upgrade` runs before any schema change; a message stops the upgrade. See [schedules.md](../architecture/schedules.md#upgrade-checks) |

#### `regex_identity_types`

An array of ingress `identity_type` strings whose bindings are matched by **case-insensitive
regex `fullmatch`** (highest `priority` wins) instead of exact string equality. The framework
registry starts empty and is populated at bootstrap from each module's declaration, so the
framework hardcodes no channel-specific type — the owning module declares its own, and disabling
the module drops it. Each entry must match `^[a-z][a-z0-9_]{0,31}$` (fits `identity_type
VARCHAR(32)`). Both the runtime matcher and the `ingress:bind` CLI validator gate on the same
`is_regex_identity_type(...)` predicate. Example: the `outlook` module declares
`["outlook_sender"]` so a shared mailbox can route inbound mail to different agent_views by sender
pattern. See [routing](../architecture/routing.md).

#### `agent_harnesses[].sandbox_package`

Declares the CLI binary your agent module needs installed in the sandbox image, plus a soft version pin. The framework enumerates these declarations at install/upgrade/doctor time — no framework code branches on harness name.

| Field | Required | Description |
|---|---|---|
| `manager` | yes | Package manager (`"npm"` today; shape future-proofs apt/pip) |
| `package` | yes | Full package spec (e.g. `@anthropic-ai/claude-code`) |
| `binary` | yes | CLI binary name on `$PATH` — used for `<binary> --version` doctor checks and the doctor row label |
| `version_env_key` | yes | UPPERCASE name of the env var seeded in `docker/.env` and consumed by the sandbox Dockerfile `ARG`. Must be unique across all modules |
| `default_range` | yes | npm-style semver range (tilde recommended), used when the customer hasn't set the env var |

The sandbox Dockerfile is **rendered** from these declarations (`cli/templates/sandbox.Dockerfile` + `render_sandbox_dockerfile`), so a third-party agent module gets its CLI installed with no framework edit. Because the rendered line is `"@scope/pkg@${YOUR_VERSION}"`, the fields are validated against a closed schema (regex per field, allow-list of managers) instead of being shell-quoted — quoting would stop the `ARG` from expanding, defeating the pin.

The **legacy top-level `sandbox_packages` array** was removed in v0.17 and is ignored. Move each entry to `agent_harnesses[].sandbox_package`.

#### `agent_harnesses[].class` — the adapter

One object wires the harness's behaviour together. The framework dispatches through it and
knows nothing about specific file formats or CLI flags. To add a new agent (OpenCode,
Hermes, …), implement these and declare the harness here:

```python
class MyHarnessAdapter:
    command_builder: CommandBuilder        # headless(ctx, req) / interactive(ctx, *, yolo)
    workspace_adapter: WorkspaceAdapter    # prepare_workspace, owned_paths,
                                           # persistent_home_paths,
                                           # inject_runtime_params(artifacts_dir, *,
                                           #     capability_token, toolbox_url),
                                           # write_credentials, credential_env,
                                           # capture_refreshed_credentials,
                                           # serialize_toolbox_connection
    authenticators: Mapping[CredentialScope, CredentialAuthenticator]

    def create_runner(self, ctx: HarnessRunContext, **kwargs): ...
```

`inject_runtime_params` carries a security contract a third-party harness must honour: it puts the
run's capability token into **the toolbox's own MCP entry only**, matched by origin *and* path
(`/mcp` or `/sse`) — never by substring, or an operator's third-party MCP server would receive it.
See [harness-contract.md](../architecture/harness-contract.md#inject_runtime_params--the-capability-injection-point).

`descriptor` is deliberately not on the adapter: the framework builds it from `di.json`, so
harnesses can be enumerated with no Python import (needed by `config:set`,
`enumerate_sandbox_packages` and `module:validate`). Protocols live in
[`src/agento/framework/harness/protocols.py`](../../src/agento/framework/harness/protocols.py);
the full contract is in [harness-contract.md](../architecture/harness-contract.md).

Class paths are dotted relative to the module directory: `src.channel.JiraChannel` resolves to `<module>/src/channel.py` → `JiraChannel`.

### system.json

Declares config fields your module needs, with types and labels. The framework resolves values through the [3-level fallback](../config/README.md) (ENV → DB → config.json). Default values belong in `config.json`.

```json
{
  "base_url": {"type": "string", "label": "Service base URL"},
  "user": {"type": "string", "label": "AI User"},
  "api_token": {"type": "obscure", "label": "API Token"},
  "max_results": {"type": "integer", "label": "Max results"},
  "project_list": {"type": "json", "label": "Projects (JSON array)"},
  "log_level": {
    "type": "select",
    "label": "Logging level",
    "options": [
      {"value": "debug", "label": "Debug"},
      {"value": "info", "label": "Info (default)"},
      {"value": "warning", "label": "Warning"},
      {"value": "error", "label": "Error"}
    ]
  }
}
```

Field types: `string`, `integer`, `boolean`, `json`, `obscure` (encrypted in DB), `select` (dropdown with predefined options), `multiselect`.

Fields of type `select` or `multiselect` require an `options` array — each entry has `value` (stored in DB) and `label` (shown in admin UI). The `config:set` CLI and admin editor validate values against the allowed options.

Resolved config is available at runtime via `get_module_config("module_name")` — returns a `dict[str, Any]`.

### events.json

Declares observers that react to framework events. See [Event-Observer System](../architecture/events.md) for full event list.

```json
{
  "job_fail_after": [
    {
      "name": "mymodule_job_fail_after",
      "class": "src.observers.JobFailedObserver",
      "order": 100
    }
  ]
}
```

Observer classes must implement `execute(event)`:

```python
class JobFailedObserver:
    def execute(self, event):
        # event.job, event.error, event.elapsed_ms
        logger.warning("Job %d failed: %s", event.job.id, event.error)
```

### data_patch.json

Declares data patches — Python classes that seed or transform data. Applied by `setup:upgrade` in topological order (respecting `require()` dependencies). Tracked in the `data_patch` table.

```json
{
    "patches": [
        {"name": "SeedDefaults", "class": "src.patches.seed_defaults.SeedDefaults"}
    ]
}
```

Patch classes implement the `DataPatch` protocol (import from `agento.framework.contracts`):

```python
from agento.framework.contracts import DataPatch

class SeedDefaults:
    def apply(self, conn):
        with conn.cursor() as cur:
            cur.execute("INSERT IGNORE INTO config ...")
        conn.commit()

    def require(self):
        # Fully-qualified names: "module/PatchName"
        return []  # No dependencies
```

`require()` returns a list of patch names that must run first (Magento's `getDependencies()`). Names use `module/PatchName` format.

### cron.json

Declares scheduled CLI commands. Collected by the root-owned renderer `/opt/cron-agent/install-crontab.py`, which rebuilds the whole crontab every minute from the installed module catalog (`schedule` rows are fired by `scheduler:tick`, see [schedules.md](../architecture/schedules.md)). Every module line runs `cron:run <module> <command>`, which no-ops when the module is disabled. See [cron-privileges.md](../architecture/cron-privileges.md).

```json
{
    "jobs": [
        {"name": "sync", "schedule": "0 * * * *", "command": "sync"},
        {"name": "publish_todo", "schedule": "* * * * *", "command": "publish jira-todo"}
    ]
}
```

`command` is the CLI subcommand name — the framework wraps it with environment loading and Docker paths. Module authors don't need to know about container internals.

### sql/ directory

Numbered SQL migration files, applied by `setup:upgrade` in module dependency order. Same convention as framework migrations.

```
my-module/
  sql/
    001_create_custom_table.sql
    002_add_index.sql
```

Tracked in the `schema_migration` table with a `module` column distinguishing framework from module migrations.

### CLI Commands

Modules contribute CLI subcommands via the `commands` section in `di.json`. Command classes implement the `Command` protocol:

```python
import argparse

class SyncCommand:
    @property
    def name(self) -> str:
        return "sync"

    @property
    def help(self) -> str:
        return "Sync recurring tasks into the schedule table"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--dry-run", action="store_true")

    def execute(self, args: argparse.Namespace) -> None:
        # Your command logic here
        ...
```

After bootstrap, the command appears as `bin/agento sync --dry-run`. Framework commands (consumer, setup:upgrade, config, token) are built-in; module commands extend the CLI dynamically.

### Onboarding

Modules can declare an interactive onboarding flow that runs during `setup:upgrade`. This is useful for modules that need to configure external systems (e.g., create Jira custom fields, set up third-party API resources) before they can work.

Declare an onboarding class in `di.json`:

```json
{
  "onboarding": "src.onboarding.MyOnboarding"
}
```

Unlike other `di.json` sections (which are arrays), `onboarding` is a single class path string — a module has at most one onboarding flow.

Onboarding classes implement the `ModuleOnboarding` protocol:

```python
import pymysql
import logging

class MyOnboarding:
    def is_complete(self, conn: pymysql.Connection) -> bool:
        """Check if onboarding was already completed.
        Typically checks if required config values exist in core_config_data."""
        ...

    def describe(self) -> str:
        """Human-readable one-liner shown when prompting the user."""
        return "Configure external system X for module Y"

    def run(self, conn: pymysql.Connection, config: dict, logger: logging.Logger) -> None:
        """Execute the interactive onboarding flow.
        config is the resolved module config (3-level fallback).
        Use input() for user prompts. Save results to core_config_data."""
        ...
```

**Lifecycle:**
- Runs as the last step of `setup:upgrade` (after migrations and data patches)
- Skipped when `is_complete()` returns `True` (idempotent)
- Skipped with `--skip-onboarding` flag (for CI/CD)
- Skipped in `--dry-run` mode
- User is prompted per module before running ("Proceed? [Y/n]")

**Error handling:** Check before creating. On failure, print a clear error and return — the user can fix the issue and re-run `setup:upgrade`.

See `src/agento/modules/jira_periodic_tasks/src/onboarding.py` for a complete example.

## Reference

See [app/code/_example/](../../app/code/_example/) for a working example with observers.

See [src/agento/modules/jira/](../../src/agento/modules/jira/) for a complete core module with channels, workflows, and commands.
