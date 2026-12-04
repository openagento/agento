# The `codex` harness

[OpenAI Codex](https://www.npmjs.com/package/@openai/codex) as an Agento harness, with
one provider: **OpenAI** (interactive OAuth, API key or access token).

At workspace-build time the adapter writes `.codex/config.toml` — model, the optional
`codex/approval_mode`, and the Toolbox MCP entry (plus anything from `codex/config`,
below).

Runs the OpenAI Codex CLI as `codex exec --json`. The contract it implements is in
[../architecture/harness-contract.md](../architecture/harness-contract.md).

## Model check

`agento config:test agent_view/model` logs the pool credential into a temporary HOME and reads
`codex debug models`, the account's own model list. A model not in it is `MODEL_UNKNOWN`, with near
matches. When that list cannot be read, the check reads `--bundled` and answers
`MODEL_CHECK_FAILED`, saying whether the model is in the list shipped with the CLI.

The account list is read from `$HOME/.codex/models_cache.json`, which only a successful refresh
writes. The command's stdout is not used for it: when the refresh fails, codex prints its bundled
list with exit 0. codex-cli 0.137.0 cannot decode today's account list (`unknown variant max`), so
with that CLI pin every Codex check answers `MODEL_CHECK_FAILED` until the pin is raised.

## Final answer

The final answer is the text of the **last** `agent_message` item. Earlier `agent_message`
items are progress notes ("I will check X"). They show in the conversation timeline, but
they are not in `job.output`. A channel such as Jira therefore posts only the final message,
not every note of the run.

## Live timeline fragments

`stream_event_mapper` (`src/stream_event_mapper.py`) turns each NDJSON event into one
framework fragment. `item.started` and `item.completed` of one action share `item.id`,
which becomes `call_id`.

| Event | Fragment |
|---|---|
| `item.started` `command_execution` | `tool.started`, `tool_name` = `shell`, `input` = `command` |
| `item.started` `mcp_tool_call` | `tool.started`, `tool_name` = `tool`, `input` = JSON of `arguments` |
| `item.completed` `agent_message` | `assistant.text` |
| `item.completed` `reasoning` | `assistant.reasoning` (the builder passes `-c model_reasoning_summary=auto`, so the item carries a summary) |
| `item.completed` `command_execution` | `tool.completed`, `output` = `aggregated_output`, `is_error` when `exit_code` is not 0 |
| `item.completed` `mcp_tool_call` | `tool.completed`, `output` = text blocks of `result.content` (or the error message), `is_error` when `error` is set |
| `turn.failed`, `error` | `error` |

`codex exec --json` sends whole items only, so codex emits no `assistant.partial`: its text
appears when the message completes.

## `codex/config` — native config.toml passthrough

**Never put a credential in this field.** It is stored unencrypted in `core_config_data`
(a `runtime_config_fields` entry may not be `obscure`), it is readable with
`config:get` / `config:list`, and it is written into a file inside the agent container —
which by design holds no credential. `mcp_servers` is refused in this field (a remote MCP server is a connector, see
[mcp_gateway.md](mcp_gateway.md)). MCP credentials belong in the Toolbox.

| | |
|---|---|
| Path | `codex/config` |
| Format | raw Codex `config.toml` (TOML) |
| Destination | `.codex/config.toml` in the build |
| Merge rule | deep-merged **over** the block Agento generates — the operator wins on a key collision |
| Invalid value | fails the workspace build (it is never silently skipped) |

Agento writes **no** `sandbox_mode` and **no** `approval_policy` of its own. Headless
runs bypass the sandbox through a CLI flag (below), and the same file is the HOME an
*interactive* `agento run` uses — a generated "never ask" there would silently remove
that session's approval prompts. Only this field puts those keys in the file.

In the admin panel Config screen (and in the deprecated `agento admin`) the field is on the
**agent_view** node, beside the harness selector —
it is listed only when this view's harness is `codex` (see
[harness contract](../architecture/harness-contract.md#harness_option--showing-the-field-where-it-is-set)).

```bash
# Block all network access at the OS sandbox level for one agent_view.
agento config:set codex/config 'sandbox_mode = "workspace-write"' \
  --scope=agent_view --scope-id=<id>
```

### Setting `sandbox_mode` also drops a CLI flag

Headless runs normally carry `--dangerously-bypass-approvals-and-sandbox`, which
overrides `config.toml` wholesale. Agento therefore **omits** that flag for a run whose
`codex/config` sets `sandbox_mode`; without that, the operator's sandbox would be
silently dead. With no blob, or a blob that sets no `sandbox_mode`, the flag stays and
behaviour is unchanged.

**Unverified on the pinned CLI:** whether `codex exec` honours `sandbox_mode` from
`config.toml`, and whether the OS sandbox actually blocks network in the shipped image,
could not be confirmed here — no Codex credential in the pool is accepted by the backend
(`403 Forbidden` from `chatgpt.com/backend-api/codex/*`, on both 0.137.0 and 0.157.0), so
the probe run ends before any command executes. The reporter observed the behaviour on
0.145.0, which the pinned 0.157.0 is past. Treat the network block as untested until
someone re-runs the probe with a working credential.

### Shapes the writer cannot emit

Agento serialises `config.toml` itself with a small TOML subset: scalars, nested tables
and arrays of scalars. An array of tables (`[[profiles]]`) is rejected with an error
naming the key — express it as nested tables instead.

## See also

- [Harness contract](../architecture/harness-contract.md)
- [The `claude` harness](claude.md), [the `pi` harness](pi.md)
