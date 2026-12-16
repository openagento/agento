# MCP Tools

Tools are exposed to the AI agent via MCP (Model Context Protocol). The Toolbox serves two transports: streamable HTTP at `/mcp` (used by Claude and Codex natively, and by Pi through its bridge extension) and SSE at `/sse` (deprecated, still served for compatibility and operator-pinned `type: sse` entries). The Toolbox discovers and registers tools from modules at startup.

## Architecture

```
Agent (runner-<i>)                      Toolbox
┌─────────────┐    MCP/HTTP   ┌─────────────────────────┐
│ Claude CLI   │◄────────────►│ MCP Server (:3001)      │
│ reads .mcp.json             │                         │
│                             │ ┌─────────────────────┐ │
│                             │ │ config-loader.js    │ │
│                             │ │ scans modules/core  │ │
│                             │ │ + modules/user      │ │
│                             │ └─────────┬───────────┘ │
│                             │           │             │
│                             │ ┌─────────▼───────────┐ │
│                             │ │ Adapter Tools       │ │
│                             │ │ (mysql, mysql_root, │ │
│                             │ │  mssql, opensearch) │ │
│                             │ ├─────────────────────┤ │
│                             │ │ Module Tools        │ │
│                             │ │ (jira, email,       │ │
│                             │ │  schedule, browser) │ │
│                             │ └─────────────────────┘ │
└─────────────┘               └─────────────────────────┘
```

## Two Types of Tools

### Module Tools (from toolbox/ directories)

Discovered by convention from `<module>/toolbox/*.js` files. Each file exports a `register(server, context)` function.

**Core module** (`src/agento/modules/core/toolbox/`):

| Tool | Description |
|------|-------------|
| `email_send` | SMTP email (whitelisted recipients) |
| `schedule_followup` | Schedule future task execution |
| `browser_navigate`, `browser_screenshot`, etc. | Playwright browser |

**Jira module** (`src/agento/modules/jira/toolbox/`):

| Tool | Description |
|------|-------------|
| `jira_search`, `jira_get_issue`, `jira_add_comment`, `jira_get_attachment` (opt-in), etc. | Jira Cloud integration; on-demand attachments include image blocks when supported ([details](../modules/jira.md#attachments-in-the-thread)) |

**Outlook module** (`src/agento/modules/outlook/toolbox/`):

| Tool | Description |
|------|-------------|
| `outlook_get_message`, `outlook_get_attachment`, `outlook_reply`, `outlook_send_mail`, `outlook_mark_processed`, `outlook_list_thread` (opt-in) | Microsoft 365 / Graph email channel (opt-in; sender/recipient allow-listed; reads bound to the triggering message, or — when `outlook_list_thread` is enabled — to the trigger's own conversation). See [outlook.md](../modules/outlook.md). |

**Versioned artifacts module** (`src/agento/modules/versioned_artifacts/toolbox/`):

| Tool | Description |
|------|-------------|
| `versioned_artifact_init`, `versioned_artifact_list`, `versioned_artifact_get_current`, `versioned_artifact_list_versions`, `versioned_artifact_create_draft`, `versioned_artifact_materialize`, `versioned_artifact_save_version`, `versioned_artifact_diff`, `versioned_artifact_publish`, `versioned_artifact_discard_draft` | Versioned file trees — the whole lifecycle (opt-in; each scope owns what it creates and additionally uses whatever `allowed_artifacts` grants it). See [versioned-artifacts.md](../modules/versioned-artifacts.md). |

**Subagent module** (`src/agento/modules/subagent/toolbox/`):

| Tool | Description |
|------|-------------|
| `agent_run` (opt-in) | Delegate a task to an agent_view as a child job. Returns the child `job_id` at once. Own view, or a view in `subagent/allowed_agent_views`; max 3 levels deep, max `subagent/max_children_per_job` sub-agents per job (per agent line below the root). An optional `job_id` continues an earlier child's session. |
| `agent_result` (opt-in) | Read the status of a job delegated from this job's line, its `output` after `SUCCESS`, or its `error_class` after `FAILED`/`DEAD`. A job reads the children its own line started (any turn of that line), never a sibling branch or a grandchild. |

See [subagent.md](../modules/subagent.md).

**Scheduler module** (`src/agento/modules/scheduler/toolbox/`):

| Tool | Description |
|------|-------------|
| `schedule_create` (opt-in) | Create a recurring schedule (`title, prompt, rrule, starts_at?, timezone?, enabled?`) in the caller's view. Owner: the job's `account` user (checked: active, `scheduler.own`, reaches the view, under `scheduler/limits/max_per_user`), else the caller view (under `scheduler/limits/max_per_agent_view`). |
| `schedule_update` (opt-in) | Change a schedule the caller reaches; a timing change leaves the next fire to `scheduler:tick`. |
| `schedule_list` (opt-in) | The schedules of the caller's view that the view or the job's user owns; `editable: false` for another module's rows. |
| `schedule_delete` (opt-in) | Soft-delete a schedule the caller reaches; the tick removes it and retitles its conversation. |

See [scheduler.md](../modules/scheduler.md).

**User modules** (`app/code/<name>/toolbox/`):

Custom JS tools for your deployment — same convention.

### Adapter Tools (config-driven, from module.json)

Registered dynamically from `module.json` tool declarations:
- Each module declares tools with type + field schemas
- Config resolved via 3-level fallback (ENV → DB → config.json)
- Tools missing required config (host, pass) are skipped with a warning
- The declared `type` fixes the tool's capability at review time — `mysql` is read-only, `mysql_root` is full read/write. No runtime config can promote a `mysql` tool. See [built-in-adapters.md](built-in-adapters.md#mysql-root-full-readwrite).

## Tool Registration Flow

1. `config-loader.js` scans `modules/core/*/` and `modules/user/*/`
2. **Adapter tools:** resolves config fields, groups by type, passes to adapter register functions
3. **Module tools:** discovers `toolbox/*.js` files, dynamically imports, calls `register(server, context)`
4. Context provides: `{ app, log, db, playwright }` — no global imports needed in module JS

Source: [src/agento/toolbox/config-loader.js](../../src/agento/toolbox/config-loader.js)

## Further Reading

- [Adding a Tool](adding-a-tool.md) — end-to-end tutorial (MySQL example)
- [Built-in Adapters](built-in-adapters.md) — mysql, mysql_root, mssql, opensearch
- [Creating an Adapter](creating-an-adapter.md) — add a new adapter type
