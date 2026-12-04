# MCP gateway module (Connectors)

A **connector** is a remote MCP server. The toolbox reads its tool list and keeps each tool as a
normal Agento tool. An agent never holds the server's credential and never talks to the server: it
calls the tool in the toolbox, and the toolbox calls the server. This page covers the data, the sync, the call path,
the review, the API, the CLI and the panel.

- **Module:** `src/agento/modules/mcp_gateway/`
- **Depends on:** `agent_view` (`sequence`). `"dynamic_tools": true` in `module.json` lets the module
  add tool rows at run time through the framework `module_tool` table (see
  [module.json](module-json.md)). Tools stay **off** until you enable them (TBX).

## Data

| Table | What it holds |
|-------|---------------|
| `mcp_connector` | One row per server: `identifier`, `name`, `url`, `auth_type` (`none`, `bearer`, `headers`), public headers, secret headers (encrypted, only the toolbox decrypts them), `status`, `config_revision`, `synced_revision`, `last_error` (a fixed code or a list of skipped tool names). |
| `mcp_connector_tool` | Per discovered tool: the exact `remote_name`, title, output schema, annotations, first and last seen. |
| `module_tool` (framework) | The declaration of each tool, and one **master switch** row named like the identifier. |
| `tool_catalog` (framework) | The review state of each tool: `contract_hash` against `reviewed_hash`. |

`remote_name` uses a no-pad binary collation: names compare byte for byte, so `ab` and `ab ` are two
keys. The code also matches the exact string.

## Names

The identifier is `[a-z][a-z0-9_]{1,15}` with no `__`. It must not equal the name of a native tool (`CONNECTOR_NAME_CONFLICT`, 409): a connector owns only
its own `tools/<name>/*` keys (its master switch and its `<identifier>__*` tools). Switch and delete check again, so a
native tool declared later keeps its keys. The check reads the manifests of EVERY discovered module, also a
disabled one, so a tool name stays native after the module is enabled again. A tool name is `<identifier>__<name>`:

1. Lowercase the remote name. Each character outside `[a-z0-9_]` becomes `_`. Runs of `_` become one. `_` is cut at both ends.
2. A full name is at most 50 characters (64, less the 14 characters of `mcp__toolbox__`). A longer name is cut to 43 characters, then `_` and the first 6 hex characters of `sha1(remote_name)` are added.
3. The name is made **once**, at first discovery, and stored. A later sync never renames a tool.
4. Two remote names that make the same tool name: the first in byte order keeps it. The other is **skipped** with the reason `collision`. A name already used by another module is skipped the same way.

## Sync

`syncConnector` (`toolbox/sync.js`) reads the tool list, then writes all rows in one transaction.

- One sync runs per connector (named lock `mcp_sync:<id>`). A second one answers `sync_in_progress`. The write step also takes the lock `mcp_tool_limit` (released in a `finally`; if a release fails, the pooled connection is destroyed, not reused), so two connectors cannot pass the shared 500-tool limit together.
- A credential is checked before any request: a bearer token is one non-empty `Bearer <token>`, a `headers` connector has at least one secret header, a `none` connector has none, and no value is empty. A header value (public or secret) holds only printable ASCII (0x20 to 0x7E): a tab, CR, LF, other control char, accent or other non-ASCII char is refused, so the UTF-8 bytes and the Latin-1 bytes of a value are the same as the bytes fetch sends. Spaces at both ends are cut, as fetch cuts them (no other blank is cut), and the echo check looks for the sent value, the bearer token (when the header is a bearer), and the standard Base64 form of each. A wrong shape gives `connector_config_invalid` and the server gets no request.
- A write checks `config_revision`. If the config changed during the sync, the sync writes nothing (`connector_changed`).
- **First discovery counts as reviewed.** A tool whose contract (description, title, input schema) changes gets `reviewed_hash = NULL` and `revision + 1`: it is off until a person reviews it again. A tool that is gone gets `present = 0` and keeps its name.
- A tool the registry cannot keep exactly (a schema keyword outside the allow-list, a name that cannot be used, a too-big field) is **skipped**. Its name and reason go to `last_error`. No schema is weakened.
- If the server sends back a secret header value, in any key or value, the sync fails with `connector_snapshot_rejected` and writes nothing.
- The two tries of one sync share one byte budget. A failed sync keeps the last snapshot. `status` is `degraded` after an earlier good sync and a network failure, otherwise `error`.

Limits: 20 pages, 500 tools, 8 MB per sync (counted on the wire while the body streams, so a big body is cut, not buffered); 500 present tools in all connectors; 500 absent rows per
connector. A sync over a limit fails with a code and changes no tool row. The server is never
followed through a redirect.

Error codes: `sync_in_progress`, `connector_not_found`, `connector_changed`,
`connector_snapshot_rejected`, `connector_tool_limit`, `connector_absent_limit`,
`connector_name_conflict`, `connector_config_invalid`, `connector_secret_unreadable`,
`connector_auth_failed`, `connector_rate_limited`, `connector_redirect_refused`,
`connector_unavailable`, `connector_protocol_error`, `connector_bound_exceeded`.

## Egress guard (step 3a)

Every request to an upstream goes through one guarded fetch
(`toolbox/egress.js`). There is no unguarded default: `listUpstreamTools`
fails with `connector_config_invalid` when it gets no fetch.

- Only `https`. `http` is allowed for a host in the allow-list, with no credential.
- A URL with user info is refused.
- A redirect is not followed. The guarded fetch refuses any 3xx, on a POST and on the optional SSE GET
  alike, and discovery fails with `connector_redirect_refused`.
- `hasCredential`, `secretExceptionApproved` and `allowedPrivateHosts` have no default and must have the
  right type (boolean, boolean, string). A missing or wrong value fails with `connector_config_invalid` before any network call.
- Host names of Agento services (`db`, `mysql`, `web`, `toolbox`, `cron`,
  `artifacts`, `proxy`, `runner-*`) and `metadata.google.internal` are refused.
- Address classes: public, private (the allow-list may open it), denied
  (special-use ranges, nothing opens it) and protected (metadata IPs and the
  toolbox's own interface networks, checked before the allow-list, also in
  IPv4-mapped, NAT64 and 6to4 forms).
- Each DNS answer is checked at connect time (DNS rebinding). One bad answer
  refuses the request. A lookup failure refuses.
- The converter `json-schema-zod.js` is exact or it refuses: a keyword or combination zod cannot enforce
  exactly (pattern, tuple items, an enum value that breaks `type`, a `required` name with no property) throws
  `UnsupportedSchema`, and the gateway skips that tool. An object keeps extra keys unless
  `additionalProperties` is false. `default` never fills a value. The browser passthrough keeps its own
  converter. The converter reaches modules through the registration
  context. The toolbox `decrypt` reaches the module the same way.

The guarded fetch only forwards. One `boundedFetch` (in `listUpstreamTools`) counts the bytes, so a byte is
charged once. The discovery deadline joins the signal of every request the SDK sends, also the optional GET.

## Call path (step 3b)

`toolbox/gateway.js` registers one tool for each present, reviewed callable row (a master row has no handler).
Each agent session has its own clients: at most 8, one for each connector, opened on the first call and closed
when the session closes (a call from the invoke route has no session, so its client closes after the call).
A new `config_revision` opens a new client.

- Per call, the dispatcher runs the dynamic check: the live row, the catalog approval and `dynamicToolGate`, in
  one snapshot. The handler uses only what the gate returned, never an argument. A refusal is `unavailable`.
- The gate accepts a tool while its connector exists and `synced_revision = config_revision`. The batch form
  uses two reads for any number of tools.
- The gate checks the binding of a tool: the `mcp_connector_tool` row must point to the connector the tool's
  `requires` names. `requires` falls back to the tool name only when it is absent (`null`), never for an empty string.
  The batch form (JS and Python) and the per-call form apply this one rule; one table,
  `tests/fixtures/mcp_gate_parity.json`, feeds both languages.
- A superseded session client (new revision or new policy key) is closed when its last running call ends, also when
  it was still opening; a client is never left outside the session map. The session keeps a set of ALL its clients
  (active and superseded), and closing the session closes the whole set, also a client with a running call.
- A per-connector limit (`limits/max_concurrent_per_connector`) gives `connector_busy` at once. There is no queue.
- A result over `limits/max_result_bytes` is cut on the stream: the call answers `result too large`.
- Errors: 401/403 `connector_auth_failed`, 429 `connector_rate_limited` (with Retry-After as a bounded integer, at most 3600 s, and left out when it is a form of a secret), 5xx and timeout
  `connector_unavailable`. A session is opened again once, before any request. `tools/call` is never retried.
- Every returned content block is rebuilt from an allow-list of fields per type (text, image, audio, resource_link,
  resource). Text-like strings (`text`, `uri`, `name`, `title`, `description`) are redacted in place. The type, the MIME
  type, base64 (`data`, `blob`) and numbers (`size`) are never rewritten: an optional field that matches a secret form is
  omitted, and a block whose type, required field or body matches one (or that is of an unknown type, or malformed) is
  replaced WHOLE by the local block `{type: 'text', text: '[redacted]'}`. Other fields (`annotations`, `_meta`) are dropped.
  The envelope is ours: fixed field names, a boolean `isError`, `structuredContent` only when it is an object (a secret
  scalar in it becomes the marker string). The result stays valid against the MCP `CallToolResult` schema.
  The call is read with the loose SDK `ResultSchema`, not `CallToolResultSchema`, so one unknown or malformed block
  never rejects its valid siblings: only that block becomes the local block. A block type is looked up as an own key
  (`constructor` and `__proto__` are no type). Every rebuilt block must also pass the SDK `ContentBlockSchema` (bad base64
  in `data` or `blob` gives the local block). The envelope is checked before any redaction: `content` not an array,
  `isError` not a boolean, or `structuredContent` not an object gives `connector_protocol_error` for the whole call.
  Error text is always a fixed code.
- Every secret form is replaced with `[redacted]` in the result (keys and values, any depth; a number, a boolean or null is checked by its text), in ONE pass over the
  original text, so a marker is never searched again. The `limits/max_result_bytes` limit is checked again after the
  redaction, because a short secret grows into the longer marker.
- The egress policy (`network/allowed_private_hosts`) and the limits are read
  again on EVERY call, never at the registry build. A session client is kept only while its connector revision and its
  policy key are the same; a change closes it. A policy that cannot be read ends the call (`connector_unavailable`).
- One schema path: the dispatcher validates the arguments with the full schema (`jsonSchemaToZod`, root rules such as
  `additionalProperties` kept). A root with no `additionalProperties` is closed, as the discovery treats it; an open
  root is skipped at the sync. A tool whose schema the converter refuses is not registered.
- The Python availability applies the same rule as the dispatcher: the module declares `dynamic_tool_gates` in
  `di.json` (`src/gate.py`), `declared_tools()` marks a tool not registrable while its connector is not synced, and
  `tool_risk` counts a dynamic tool only when the frozen policy binds its live identity.
- A frozen test policy runs a dynamic tool only if `bound` holds `<module>/<tool>@<module_tool.id>:<contract_hash>`.
  A stubbed tool needs no binding. A legacy policy never runs one.

## Review and labels

A connector tool is one row in `tool_catalog` (source `module:mcp_gateway`). The first discovery counts as
reviewed. A changed contract revokes the approval (`reviewed_hash` NULL, `revision` +1). A new origin revokes the
approval of every tool of the connector at once, and a sync of a pending snapshot (`synced_revision` NULL) revokes
too, even when the definitions are equal. So a review given between the change and the sync does not survive.
Labels and review use the normal tool screens: no connector page has its own copy.

## API (`/api/mcp_gateway/connectors`)

One leaf, `mcp_gateway`, covers every route (view, change and secrets). The connectors screen sits in the Administration group (`group: "admin"` on the route).

| Route | Leaf | What |
|-------|------|------|
| `GET /`, `GET /<id>` | `mcp_gateway` | List; one connector with what a delete removes |
| `POST /` | `mcp_gateway` | Create, then the first sync. |
| `PATCH /<id>` | `mcp_gateway` | Name, URL, public headers, auth type. A `bearer_token` (any value) or a secret header is refused with `CONNECTOR_USE_SECRETS_ROUTE`: write secrets with `PUT /<id>/secrets`. An unknown key is `CONNECTOR_UNKNOWN_FIELD` |
| `PUT /<id>/secrets` | `mcp_gateway` | Write-only. Replaces every secret header and the token, then syncs |
| `POST /<id>/{test,sync,enable,disable}`, `DELETE /<id>` | `mcp_gateway` | Test and sync run in the toolbox |

The body never holds a secret value: only the secret header names. A new origin clears the saved secrets. Every
refusal has a `code` (`CONNECTOR_*`, or the sync codes above) and the panel shows its text.
The backend never decrypts a secret. It writes ciphertext and keeps the header names in `secret_header_names`.
The toolbox routes `/admin/mcp_gateway/{test,sync}` take a viewless `internal_rest` capability that only `web` and
`cron` can mint.

## CLI and cron

`connector:add|list|update|delete|test|sync|enable|disable` ([details](../cli/connector.md)). `connector:sync` with
no identifier runs every hour (`cron.json`) for each enabled connector. When the status of a connector changes, the
event `connector_status_change_after` is dispatched by one function (`service.apply_sync_result`) for the panel, the
CLI and cron alike. The `app_monitor` module turns it into an alert.

## Panel

The connector API view has `tool_count` and `review_count` (tools whose contract the admin has not reviewed). The
edit page shows the status, both counts and a Refresh tools button. The edit page polls like the list and keeps typed values.
The admin tools API sends an explicit `review_needed` (the live contract is not approved in the catalog). Only that
state shows "Review needed" (it points to Tools > Catalog, where an admin approves the tool; a first review counts too); a tool blocked for another reason (for example a pending sync) shows "Blocked".

The page `/connectors` lists connectors (status, tool count, last sync, a "sync missed" mark after 2 hours) and
refreshes every minute. Row actions: Edit, Test, Refresh tools, View tools, Delete (with counts). The form has a
write-only token and a header table with a secret flag. Texts: English and Polish.
