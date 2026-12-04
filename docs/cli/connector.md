# connector

Manage connectors (remote MCP servers) from the CLI. See [the module](../modules/mcp_gateway.md).

| Command | Shortcut | What |
|---------|----------|------|
| `connector:add <id> --name N --url U [--auth none\|bearer\|headers] [--header NAME=VALUE]… [--secret-header NAME]…` | `con:ad` | Add a connector, then read its tools. A secret is read from stdin or a prompt, never from argv |
| `connector:list` | `con:li` | List connectors |
| `connector:update <id> [--name] [--url] [--header]…` | `con:up` | Change a connector |
| `connector:delete <id>` | `con:de` | Delete it with its tools, switches and labels |
| `connector:test <id>` | `con:te` | Open a session and list tools. Writes no tool |
| `connector:sync [<id>] [--cron]` | `con:sy` | Refresh the tools. With no id: every enabled connector |
| `connector:enable <id>` / `connector:disable <id>` | `con:en` / `con:di` | Switch the master tool. Each tool keeps its own switch |

`connector:add`, `connector:update`, `connector:sync` and `connector:test` print the same sentence as the panel for each
refusal or sync code (one catalog: `i18n/en.json` `error.<CODE>` of the module).
A REPORTED sync failure (the command ran and printed `failed. <sentence>`) exits 1 for `connector:add`,
`connector:update` and a manual `connector:sync`. It exits 0 for `connector:sync --cron` (with or without an id, so one bad
connector does not stop the hourly run) and for `connector:test`, which only reports its result (unchanged).
A command error (connector not found, a refusal such as `CONNECTOR_BAD_NAME`) exits 1 for every command, `--cron` included.
A parser error (a missing or unknown argument) exits 2, as argparse does, before the command runs.
`connector:enable`
does no sync, so it has no sync exit code.
`tool:enable` and `tool:disable` know a connector tool, but the toolbox runs it only after its contract is reviewed.

A new connector is on: its master switch is set at create, and each of its tools stays off until it is enabled. A new origin clears the saved secrets. The CLI runs as the trusted backend, so it may
set secrets.
