# Configuration System

Magento-inspired 3-level config resolution with encrypted secrets.

## Fallback Hierarchy

```
┌─────────────────────────────────────────┐
│  1. ENV var (highest priority)          │  CONFIG__MODULE__TOOLS__TOOL__FIELD
├─────────────────────────────────────────┤
│  2. DB: core_config_data (scoped)      │  bin/agento config:set path value [--scope=S --scope-id=N]
│     agent_view → workspace → default   │
├─────────────────────────────────────────┤
│  3. config.json (lowest priority)      │  modules/{name}/config.json
└─────────────────────────────────────────┘
```

Most specific wins. Each level overrides the ones below it.

DB values support Magento-style scoping: `--scope=agent_view --scope-id=1` overrides `--scope=workspace --scope-id=2` overrides `default/0`.

## When to Use Each Level

| Level | Use Case | Example |
|-------|----------|---------|
| **ENV** | Docker/K8s deployments, CI overrides | `CONFIG__JIRA__HOST=https://staging.atlassian.net` |
| **DB** | Secrets, per-installation overrides | `bin/agento config:set jira/token` (omit value → paste prompt; see [cli/config.md](../cli/config.md#secrets--never-pass-on-the-command-line)) |
| **config.json** | Shared defaults across deployments | `{"tools": {"mysql_prod": {"port": 3306}}}` |

## How It Works at Runtime

There is **one resolver per language**, both implementing the same ENV → DB → config.json fallback:

- **Python framework + modules:** `ScopedConfigService` in [config_resolver.py](../../src/agento/framework/config_resolver.py). Every fallback read goes through it — `svc.get(path)` (raw string), `svc.get_module(name)` (typed config), `svc.resolve_field_with_source(...)` (admin/CLI display). Built once per `(scope, scope_id)` over pre-merged scoped overrides.
- **Toolbox (Node):** [config-loader.js](../../src/agento/toolbox/config-loader.js) — a deliberately separate mirror (the toolbox is designed to be the only container that holds tool credentials, with one documented exception: the SSH private key used for git — see [DECISIONS.md](../../DECISIONS.md) D-SSH-1; known gaps: [zero-trust.md](../architecture/zero-trust.md#known-exceptions-and-debt)). Kept behaviorally in sync; not merged with the Python service.

Toolbox reads config at each MCP session:

1. Scans `/modules/*/module.json` for tool definitions
2. Loads all `core_config_data` rows from DB (one query, cached per session)
3. For each tool field: checks ENV → DB → config.json
4. Passes resolved config to tool adapter

## Harness-owned runtime config (`runtime_config_fields`)

Most config is read by a module at run time. A harness sometimes needs one of its **own**
module's values *while the command line is being built* — a flag toggled per agent_view,
say. Those fields must be allow-listed in the harness declaration:

```json
{ "id": "example", "runtime_config_fields": ["builtin_tools"], ... }
```

They then resolve into `HarnessRunContext.harness_config` (readable by that harness's
`CommandBuilder`) and are also offered to `WorkspaceAdapter.prepare_workspace` as
`harness_config=…` for settings that have to be written into a build-time file — supplied
only when the adapter's signature accepts the keyword, so an older third-party adapter
keeps working. Three properties are deliberate, and they are a security
boundary rather than a convenience:

- **The namespace is the declaring MODULE, not the harness id.** Paths are
  `{module}/{field}`, and the two names are not interchangeable — the test fixture
  `fake_harness` declares harness id `fake`.
- **Resolution is per-path (`svc.get`), never `resolve_all()`.** `resolve_all()` resolves
  every declared path and decrypts every module's `obscure` values along the way; this
  dict is used to build a command line.
- **Secrets are refused**, at `module:validate` *and* at registration, before any DB
  change. A field is a secret when its schema is `{"type": "obscure"}`. A schema entry
  that is not an object is refused too — it carries no `type`, so it cannot be proven
  safe. A misconfiguration here fails the boot rather than silently skipping the harness.

See [architecture/harness-contract.md](../architecture/harness-contract.md).

## Agent-view runtime: harness / provider / model / priority

The per-job runtime profile (`agent_view/harness`, `agent_view/provider`, `agent_view/model`, `agent_view/scheduling/priority`) resolves through the same `ScopedConfigService`, so **ENV overrides apply**:

```bash
CONFIG__AGENT_VIEW__HARNESS=codex      # the program driving the agent
CONFIG__AGENT_VIEW__PROVIDER=openai    # the model/API vendor it talks to
CONFIG__AGENT_VIEW__MODEL=gpt-5.4-mini
CONFIG__AGENT_VIEW__SCHEDULING__PRIORITY=80
```

Setting `PROVIDER` alone is a **pre-0.15** shape: back then that key held what is now the
harness. It still works — a provider naming a registered harness is recognised as legacy
and mapped to that harness plus its default provider — but set both going forward. See
[harness-contract.md](../architecture/harness-contract.md#pre-015-compatibility).

Precedence for the model specifically: an explicit `--model` flag on `agento run` / `agento e2e` / replay **wins over** ENV/DB config; with no flag, `CONFIG__AGENT_VIEW__MODEL` (ENV) beats the DB value, which beats `config.json`.

### Workspace build honors ENV too

Workspace materialization (`.mcp.json`, `.codex/config.toml`, `.claude.json`, `AGENTS.md` / `SOUL.md`; the non-secret `.ssh/` files are written per run, not into the build) is built from `ScopedConfigService.resolve_all()` — the **full effective config**, each path resolved ENV → DB → config.json. Its key set is the union of DB-override keys, `CONFIG__*` env keys, and every declared module config field — so provider-specific fields set only via ENV (`CONFIG__AGENT_VIEW__CODEX__APPROVAL_MODE`, `CONFIG__AGENT_VIEW__CLAUDE__PERSONALITY`, …) **and** `config.json`-only defaults (e.g. `agent_view/harness`) both participate. (Tool-field `config.json`-only defaults are excluded — they configure toolbox-side tools and never materialize into the build; tool overrides set via DB/ENV are still included.) The build's freshness checksum hashes that same resolved view, so changing any override or shipped default (then recreating the container, since `CONFIG__*` is read at process start) drifts the checksum and the next job-claim **rebuilds** the workspace. One resolver drives both the checksum and every materialized file — no separate DB-only path.

## Access Restrictions (`access`, `allowEnv`)

Two `system.json` keys narrow **who** may resolve a field and **which source** may supply it. Both are
enforced in **both** resolvers — Python (`framework/config_resolver.py`) and the toolbox mirror
(`src/agento/toolbox/config-loader.js`) — so neither language is a way around the other.

```json
{
  "outlook_client_secret": {
    "type": "obscure",
    "label": "Graph client secret",
    "access": "toolbox_only",
    "allowEnv": false,
    "showInDefault": false
  }
}
```

- **`"access": "toolbox_only"`** — Python never resolves the field, so it is never decrypted outside
  the toolbox. `resolve_field` returns `None` with source `toolbox_only`; a **direct**
  `ScopedConfigService.get()` **raises** `ToolboxOnlyConfigError`, because a direct read is a bug in
  the caller; the bulk `resolve_all()` walk simply **omits** the path (walking every declared field is
  not a read of that one). `get_module()` sees `None`, exactly like an unset value.
- **`"access": "operator_only"`** — the panel cannot set or delete the field, even for a user who may
  edit config (refusal `CONFIG_USE_CLI`). `config:set` and the CLI still work. Use it for a field
  that decides where a secret goes. Example: the SMTP relay host, port, user and sender, because account
  mail carries reset and invite tokens to that relay. The value stays readable in the panel.
- **`"allowEnv": false`** — the ENV source is refused for this field. `CONFIG__OUTLOOK__OUTLOOK_CLIENT_SECRET`
  is ignored rather than honoured, and `module:validate` **fails the deploy** that sets one, so a
  misconfiguration is loud instead of silent. Use it for anything that must not travel as plaintext in
  a container environment.
- The two are independent: `allowEnv: false` alone closes the ENV hole for a field a Python process
  still legitimately needs (`app_monitor`'s SMTP password today).
- Combine with `showIn*` (below) to also keep the value off the DEFAULT scope, so `bootstrap()`'s
  DEFAULT-only walk never sees the row at all.

See [zero-trust.md](../architecture/zero-trust.md) and
[toolbox-only secret boundary](../security/toolbox-only-secret-boundary.md).

## Review Fingerprint (`review_fingerprint`)

`"review_fingerprint": true` marks a field that names the system a module's tools talk to (for
example `jira/jira_host`). When its value changes in any scope, in `config.json` or in its
`CONFIG__*` variable, every tool of the module goes back to admin review in the tool catalog.
Only hashes of the values are stored. `module:validate` refuses the flag on an `obscure` or a
`toolbox_only` field. See [Adding a tool](../tools/adding-a-tool.md#tool-catalog-and-review).

## Scope Restrictions (`showIn*`)

Fields declared in a module's `system.json` may restrict which scopes allow editing, using Magento-style flags:

```json
{
  "timezone": {
    "type": "string",
    "label": "IANA timezone",
    "showInDefault": true,
    "showInWorkspace": false,
    "showInAgentView": false
  }
}
```

Rules:

- All three flags are optional; missing flags default to `true` (editable at that scope).
- Fields without any `showIn*` declaration remain editable on every scope — backward compatible.
- Enforcement is in CLI (`config:set`) and in the admin TUI (edit blocked with a `[readonly]` badge). No DB constraint is applied.
- Applies equally to module-level fields (`module/field`) and tool fields (`module/tools/tool/field`).

## Numeric Bounds (`min`, `max`)

A `system.json` field of type `integer` or `number` may declare `min` and/or `max`. Either one
alone is enough; a field that declares neither is never bound-checked.

```json
{
  "stream/max_per_user": {
    "type": "integer",
    "label": "Concurrent streams per user",
    "min": 1,
    "max": 16
  }
}
```

The bound is one rule, enforced on all three levels:

| Level | Behaviour when the value is out of bounds, unparseable, or the wrong type |
| --- | --- |
| `config:set` (DB write) | Refused, with the whole allowed range in the message. |
| `config.json` default | `module:validate` (and therefore `setup:upgrade` and `bin/test`) refuses the module. A bounded field must declare a default. |
| ENV `CONFIG__*` and a pre-existing DB row | One warning is logged and the `config.json` default is served instead. |

The two dynamic sources are substituted, not refused, because neither is validated when it is
written: an ENV var is set outside the framework, and a DB row may predate the bound. The
`config.json` default is what they fall back to, which is why that one is checked statically —
there is no second default behind it. A rejected ENV value falls straight through to the default
and does **not** promote the DB row underneath it. If a bounded field has no `config.json`
default, `resolve_field` raises rather than serve an unbounded value (SEC-9, fail closed).

### The `core/limits/*` keys

The panel limiter (see [panel.md](../architecture/panel.md#rate-limiting)) reads these six.
Every one is bounded, so no source can widen or switch the limiter off.

| Path | Default | Range | Meaning |
| --- | --- | --- | --- |
| `core/limits/window_seconds` | 60 | 1 – 3600 | Length of one counting window. |
| `core/limits/max_requests_per_user` | 120 | 1 – 10000 | Requests per window on a caller's own bucket. |
| `core/limits/max_requests_per_address` | 60 | 1 – 10000 | Requests per window on the shared address bucket. |
| `core/limits/auth_failures_before_hold` | 10 | 1 – 100 | Failed authentications that place a hold. |
| `core/limits/hold_seconds` | 900 | 1 – 86400 | How long a hold lasts. |
| `core/limits/bucket_retention_seconds` | 3600 | 300 – 604800 | Floor on how long a bucket outlives its window before `limits:prune` may delete it. |

`core/outbox/retention_days` (default 30, minimum 7) is the framework's backstop over
`job_event_outbox`: `outbox:prune` (cron, nightly) deletes every row past it, **relayed or
not**. Relayed-only would be unbounded — with the consuming module disabled nothing is ever
relayed. A module's own shorter retention over relayed rows is a faster cleanup inside this
backstop, never a replacement for it.

`core/scheduler/min_interval_minutes` (default 5, range 1 – 1440, default scope only) is the
shortest gap between two fires of one schedule. A save refuses a rule with a shorter gap
(`too_frequent`), and `scheduler:tick` skips a fire that comes sooner than this after the last one.
`core/uploads/max_bytes` (default 26214400, range 1024 – 26214400, default scope only) is the
size cap of one file a panel user stages, for a message or for a schedule.

`core/scheduler/default_timezone` (default empty, default scope only) is the IANA zone a new
schedule gets when it names none. Empty means the container's `TZ`, then `UTC`; an invalid zone
logs a warning and gives `UTC`. See [schedules.md](../architecture/schedules.md).

`core/artifacts/retention_days` (default 30, `0` keeps all) is how long `artifacts:prune` (cron,
nightly) keeps a run dir after its job ended, and a thread dir after its last job ended. The
sessions in `state/` are never pruned ([artifacts-prune.md](../cli/artifacts-prune.md)).

## Testing a stored value

A field may declare a **tester** — a probe that answers "does this credential actually work?",
reachable as the **Test** button in the admin panel, as `agento config:test <path>`, and as `t` in the
deprecated admin TUI. The probe runs in the process
that already holds the credential (the toolbox for network credentials, the declaring module for the
SSH keypair), so the framework never decrypts a secret in order to test one. Results are four-state:
`ok`, `fail`, `not_configured`, `error` — `error` means "could not check", which is not the same
claim as "your credential is wrong".

See [Config Testers](testers.md).
## `options_source` on select fields

A `select` or `multiselect` field declares exactly one of literal `options` or an
`options_source` that the framework resolves (`framework/harness/options_source.py`;
`module:validate` rejects an unknown name):

| Source | Options |
|---|---|
| `agent_harness_registry` | every installed harness ([harness-contract.md](../architecture/harness-contract.md#scoped-config)) |
| `agent_harness_providers` | the providers of the harness named by `depends_on` |
| `timezones` | `browser` ("Browser time zone", with `label_key: browser_timezone`, so the panel shows the message `panel:config.option.browser_timezone`; [i18n.md](../development/i18n.md#derived-keys)), then every IANA zone, sorted (`zoneinfo.available_timezones()`) |
| `panel_languages` | every registered panel language, the tag as the value and the language's own name as the label ([i18n.md](../development/i18n.md#languages)) |

## `maxLength` on text fields

A `system.json` field may declare a byte ceiling on its value:

```json
{
  "identity/ssh_private_key": {
    "type": "obscure",
    "label": "SSH private key",
    "maxLength": 16384
  }
}
```

- **Accepted on** `string`, `obscure`, `textarea` — the text types. Declaring it on any other type
  (`select`, `multiselect`, `integer`, `json`, …) is a manifest error.
- **The value must be a positive integer.** `"16k"`, `0`, `-1` and `true` are manifest errors.
- **The unit is UTF-8 bytes**, not characters — the limit means what the storage and the process
  environment actually see.
- **Enforced at every entry point:** `config:set` and the admin config editor both reject an oversized
  value, and `module:validate` (so `setup:upgrade` and `bin/test`) rejects a malformed declaration
  before any DB change. One shared helper, `framework/config_validation.py`, implements the rule — a
  constraint enforced in one entry point and not the other is not a constraint.
- A field with no `maxLength` is unconstrained; this is purely opt-in.

It is an **input sanity bound**, not a security mechanism. On
`agent_view/identity/ssh_private_key` it bounds a secret that travels through the process environment;
what keeps that key off disk is the per-run `ssh-agent` ([identity docs](identity.md)).

## Thread and session settings

A job runs in a thread, and by default it continues the harness session of the thread's line
([threads.md](../architecture/threads.md)). Three module settings change that. Each is a
boolean, default `1`, set at default, workspace or agent_view scope:

| Path | Read at | `0` means |
|---|---|---|
| `jira/resume_session` | the job's view, for a `jira` job of type `todo` or `followup` | the job starts a fresh session; it stays in the issue's thread and `./shared` ([jira.md](../modules/jira.md)) |
| `jira_periodic_tasks/resume_session` | the job's view, for a `jira` job of type `cron` | the same, for a periodic task ([jira.md](../modules/jira.md)) |
| `subagent/wake_parent` | the parent's view | no wake: the parent is not resumed when its children end; it polls `agent_result` or uses `schedule_followup` ([subagent.md](../modules/subagent.md)) |

```bash
agento config:set jira/resume_session 0 --scope=agent_view --scope-id=<id>
agento config:set subagent/wake_parent 0 --scope=workspace --scope-id=<id>
```

## Scheduler settings

| Path | Default | Scope | Meaning |
|---|---|---|---|
| `scheduler/limits/max_per_user` | 10 | default, workspace, agent_view (target view) | schedules one user owns; admin has no limit |
| `scheduler/limits/max_per_agent_view` | 20 | default, workspace, agent_view | schedules one agent_view owns (made by a `schedule_create` tool) |
| `scheduler/presets` | 5 presets | default | the panel recurrence list, a JSON object `{label: rrule}` |
| `scheduler/tools/schedule_{create,update,list,delete}/is_enabled` | `0` | any | the tool gates |

The core paths `core/scheduler/min_interval_minutes` and `core/scheduler/default_timezone` are
above. See [scheduler.md](../modules/scheduler.md).

## Further Reading

- [ENV Variables](env-vars.md) — naming convention, examples, and the `allowEnv: false` exception
- [core_config_data](core-config-data.md) — DB table and CLI
- [Encryption](encryption.md) — obscure fields and AES-256-CBC
- [Config Testers](testers.md) — declaring a "Test connection" for a field

### `native_config`

A harness passthrough field (`claude/settings`, `codex/config`, `pi/settings`) holds the native
config of the harness. It declares `"native_config": "json"` or `"toml"`. Then `config:set` and the
admin editor refuse a value that defines MCP servers (`mcpServers`, `mcp_servers`) and say to make a
connector instead. The harness strips those keys again when it writes the run config. A `default` with
MCP servers, or a value other than `json` or `toml`, is a manifest error (`module:validate`).
