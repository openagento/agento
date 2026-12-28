# Decision Log

Architectural and technical decisions — *why*, not *what*. For implementation details see [docs/](docs/) and code.

---

## 2026-12-28 — CI pipeline tools (D-CI-1)

Owner approval: owner, 2026-12-28 (grilling that locked `.claude/plans/ci-pipeline-tools.md`, and the
task to implement it). Five tools per module: Bitbucket Pipelines in `bitbucket`, GitHub Actions in
`github`. The modules stay separate (no shared code).

- **Gates.** Each tool is off until its own `is_enabled`. Workspace / owner from config, repo in
  `repo_allowlist`. Branch names checked, and the run tool checks the branch exists. Run starts only a
  custom pipeline / a `workflow_dispatch` workflow, refuses a double run, and refuses when it cannot
  check. Stop / cancel only a run whose creator / triggering actor is the configured agent account.
  Log reads are bounded (`tail_bytes`, 30 s) and follow a redirect once, without the token, to fixed
  vendor hosts only. A start or stop (POST) is retried only on a rate-limit answer (not processed),
  never on a 5xx.
- **SEC-9 exception.** An empty `bitbucket/pipeline_allowlist` / `github/workflow_allowlist` allows
  every pipeline / workflow of an allow-listed repo (the gate is the tool's own `is_enabled`). A missing
  value, or a value with no names, refuses every run. The list is not a security boundary: the agent
  can push a branch that changes the CI file.
- **Accepted residual channels (SEC-1)**, each with its own end condition:
  1. Code execution on a CI runner (hosted, and the self-hosted CI runner) through a push. It exists
     before this change. Ends when the agent loses push rights on the repo.
  2. The same through the run tool. Ends when `bitbucket_run_pipeline` / `github_run_workflow` is off
     for the view.
  3. Secrets the runner gives a step (repository / workspace variables, deploy keys, files on the
     self-hosted runner host) are readable by that step's code. New exposure ends when 1 and 2 are
     closed, or, for host files, with "no secrets on the host" (ROADMAP "Harden CI runners"). An
     exposed secret stays exposed until it is rotated.
  4. A secret printed into a step log reaches the agent through the log tool. Ends when the log tool is
     off for the view. The log stays at the vendor until its retention ends or the run is deleted.
  5. A step sends data over the runner's network. Ends when egress is blocked (ROADMAP "Harden CI
     runners").
- **Main is protected on the repo side** (CODEOWNERS, branch restrictions), not in agento: no
  protected-paths list, no git hook.

---

## 2026-12-01 — MCP gateway, release 1 (D-MCP-GW-1)

A **connector** is a remote MCP server kept by the toolbox.

- **Dynamic declarations.** A module with `"dynamic_tools": true` writes `module_tool` rows at run
  time. TBX-3 still holds: every tool is declared, in `module.json` or in a row. The dispatcher checks
  the live row, the catalog approval and a connector gate on every call, in one snapshot, and the
  handler uses only what the gate returned.
- **Review through the catalog.** A first discovery counts as reviewed. A changed contract, a new
  origin or a sync of a pending snapshot revokes the approval. A tool with an unknown label counts
  as worst case. Tools are off until enabled (TBX).
- **Catalog delete exception.** A row of a removed connector tool is deleted with the connector;
  the normal catalog never deletes rows.
- **Python never decrypts a secret.** The panel, CLI and cron write ciphertext and the header names.
  Only the toolbox decrypts, and it calls the server. A secret echo in a reply fails the sync.
- **Egress guard.** One guarded fetch: https, no user info, no redirect, DNS checked at connect, Agento
  service names and metadata addresses refused. An operator allow-list opens only private ranges.
- **No secret-echo gate (owner, 2026-12-01).** The setting `policy/secret_echo_exception_approved`
  is removed. A connector with a credential works at once, as in other MCP clients. The echo check
  stays: the toolbox redacts the sent value, the bearer token and their Base64 forms in a reply, and a
  sync whose reply echoes a secret fails. The owner accepts the residual risk that a trusted server
  echoes a secret in another encoding.
- **A new connector is on (owner, 2026-12-01).** `create_connector` sets the master switch in the same
  transaction as the insert, also when the first sync fails, so a fix later needs no second step. A tool
  keeps its own switch and stays off until enabled (TBX), so the switch gives an agent no tool. A good
  Test clears a failure but never the sync's note on skipped tools.
- **Toolbox start before `setup:upgrade` (2026-12-04).** cron runs `setup:upgrade` only after the
  toolbox is healthy, so the new toolbox must start on the old schema and the old grants. MySQL answers
  a table that the toolbox user may not read with "denied", not "missing". A denied `module_tool` read
  counts as "no rows" when `schema_migration` has no `064_module_tool` row, or when `schema_migration`
  is denied too (the grants from before 064). Residual risk: if the migration ran and the grant step
  then failed, the toolbox has no connector rows and no reservations until the grants are fixed.
- **Exact schema converter.** A schema that zod cannot enforce exactly is skipped; no schema is weakened.
- **Direct MCP servers are removed.** Reversal of the 2026-11-24 bullet "Direct MCP servers are
  detected per harness, not proxied" (D-TOOL-LABELS-1): the owner chose to remove them as untrusted
  (2026-11-27). The toolbox is the only MCP server of a run. The harness proves it
  (`direct_mcp_servers`) and a run with another server does not start. The field
  `agent_view/mcp/servers` is gone, a data patch prints and deletes old rows, and `native_config`
  fields refuse MCP keys. No auto-import: a stored header may hold a secret. Stdio is not supported
  (ROADMAP: Gateway stdio).

---

## 2026-12-01 — A connector header value is printable ASCII (D-MCP-GW-HEADERS-1)

A connector header value (public or secret) holds only bytes 0x20 to 0x7E. A tab, CR, LF, other
control char, accent or other non-ASCII char is refused with `connector_config_invalid`, before any
request. Why: with printable ASCII the UTF-8 bytes, the Latin-1 bytes and the bytes `fetch` sends
are the same, so the secret echo check (SEC-1) needs no encoding guess, and a Unicode blank
(U+00A0) is never cut or kept in a way that differs from `fetch`. Cost: a vendor token with a
non-ASCII char is refused at sync, before any request (the row can still be saved; a later route may refuse earlier). Real API tokens are ASCII. Revisit if a vendor needs more.

---

## 2026-11-27 — A native tool name has no `__` (D-MCP-GW-NAMES-1)

Owner, 2026-11-27 (grilling, "OK to all"): a
connector tool is `{connector}__{normalized}`, and a `module.json` tool name must not contain
`__`. The `__` is the one mark of a connector tool, so the master-name reservation (TBX-2) and the
`requires` chain never guess a connector from a name prefix.

- **Approved compatibility break, no transition.** A third-party manifest tool with `__` (for
  example `a__b`), valid before, now fails `module:validate` (so `setup:upgrade` stops before any
  DB change) and the toolbox does not register it. A transition that keeps `a__b` would make a
  native name and a connector name share one form, which is the ambiguity S3 removes.
- **A second break, same reason (TBX-2):** two tools of one deployment must not share an enablement
  key. The config resolver reads `tools/<name>/is_enabled` from one ENV variable, which folds case
  and `-` to `_`. An enabled extension that declares both `a-b` and `a_b` (or `GW` and `gw`) shared
  one switch, so `module:validate` now refuses it, and `setup:upgrade` stops before any DB change.
  The operator renames one of the two tools. A reserved connector name is matched by the same key.
- **Upgrade procedure:** [docs/modules/module-json.md](docs/modules/module-json.md#tool-names).

---

## 2026-12-13 — Requester user link (D-IDENTITY-1 to D-IDENTITY-4)

Owner (2026-12-13, grilling session) asked that the jobs and conversations of a person in Jira,
GitHub, Bitbucket or mail link to that person's panel account. The answers are quoted below. See
[docs/config/identity.md](docs/config/identity.md) and
[docs/architecture/conversation-access.md](docs/architecture/conversation-access.md#a-linked-requester).

### D-IDENTITY-1 — A link gives reader rights, nothing more

- The link is `job.requester_user_id`. The conversation owner stays NULL (Q2: "ok").
- A linked user reads the conversation and may unblock a stuck turn, the rights every non-owner
  reader has ([conversation-access.md](docs/architecture/conversation-access.md)). Post, rename, pin,
  archive and delete stay with the owner, an admin or `conversation.channel_write` (Q1, narrowed by
  Q9 "b": "write still needs `conversation.channel_write`").
- A channel with its own `conversation_access` rule decides alone; a link adds nothing there. A
  `user:<id>` key only records who asked and grants no read ("A: … Anna is removed from a schedule
  and loses read, as today").
- Read time checks the view's flag again, so turning it off removes read at once ("B: … with no
  relink").

### D-IDENTITY-2 — One rule, in one order

`identity.decide`: a `user:<id>` key links to that user; else, with `agent_view/identity/link_requesters`
off, no link; else a mapping (`user_identity`) wins; else the e-mail links, and only for `account` or
`domain` trust (Q3: "ok"; Q8: "ok"). The flag is per agent_view and off by default (Q5: "ok"). A publish
runs the rule at its INSERT and does not take the `agento.identity` named lock (only the row locks of its
`FOR SHARE` reads). Every identity writer (map, unmap, rename, create,
invite) runs it under one named lock. Its relink is batches of one value each (a key, an e-mail, the old
user), each one locking read in id order and its own commit, with the progress in the queued row; a cron
repair (`user:link-requesters --pending`) finishes a relink that failed or a crash left (SCL-1). A read
is one locking read forced on its value's index (a `--days` sweep: on the primary key, one id window a batch), with
only that equality in SQL, so it examines and locks at most one batch of its own value and waits for a publish of
that value that is not committed yet (CODE-8, SCL-1). For this, `job.requester_key` and `requester_email` are
byte-exact (`utf8mb4_0900_bin`, migration 065): with the old case- and accent-insensitive index, a relink of `ia@…`
locked and waited on a job of `ïa@…` (owner decision 2026-12-14, option 1 of the round-10 escalation). The admin
requester search keeps its fuzzy match with an explicit `utf8mb4_0900_ai_ci`. The repair has no agent_view filter
(owner: not needed), so a lock never has to be limited to one view. A mapping links all earlier jobs too
("once we assign … mapping … all previous jobs, conversations should be linked to that user").

### D-IDENTITY-3 — An admin-typed e-mail is trusted

The username is the e-mail (D-ACCOUNT-1). An address that an admin types, or that an invitation
proved, links with no verified flag (Q7: "ok"; create and invite also link: "yes"). A verified flag
is a follow-up (ROADMAP.md). Only admin may create an account with a password: a delegated holder of
`admin.users.create` creates one with no password (usable only after an admin sets one), and onboards a
person with the invitation (`admin.users.invite`), so only the mailbox owner can sign in to the address's
linked reads (owner, 2026-12-14: "Non-admin creators only invite"). An account created before this rule has
no record of its creator: the upgrade note asks the admin to check the user list before turning the flag on,
in place of a creator mark on each account (the owner chose this rule over that mark). **Accepted risk**
(owner, 2026-12-14: "Accept the risk and ship"): such an old account, made with a password by a delegated
creator, reads its e-mail's conversations once the flag is on; the list cannot show who set the password.
Listed in [zero-trust.md](docs/architecture/zero-trust.md#known-exceptions-and-debt).

### D-IDENTITY-4 — A mapping is admin only

Only the admin role maps or unmaps a channel account (D-ACCOUNT-6 applied): `user:map` /
`user:unmap` in the CLI and the Channels section of Edit user in the panel (Q4: "admin could edit
user profile and see channel mappings section and assign Jira account id from select with search").
The options are the requester keys that jobs already used and no user holds. `user:create` keeps a
plain name at the CLI with a warning (CODE-5); the panel needs an address. A plain name never links by
e-mail (Q6: "ok"); a mapping still links it.

---

## 2026-12-03 — Account management (D-ACCOUNT-1 to D-ACCOUNT-6)

Owner (2026-12-03) asked for: change own
password, recover by e-mail, language on a profile page, invite by e-mail, mass set role. The
entries below are proposals from the grilling session, except D-ACCOUNT-4, which the owner accepted on 2026-12-12.

### D-ACCOUNT-1 — The user name is the e-mail

- `user.username` is the e-mail address: lower case, 191 characters at most, one mailbox (a strict
  `local@domain` check before any mail; no second `@`, no space, no comma, no CR or LF). There is **no
  `email` column**, and the panel has **no edit of the name or the e-mail**; only the CLI `user:rename`
  changes it (it ends the sessions and the open tokens).
- A legacy name with no `@` (for example `admin`) keeps signing in and changing its password, because
  the new `USERNAME_RE` is a superset of the old one. It has no reset and no invitation until it is renamed.
- Why: one field is the login and the mail address, so there is no second identity to keep in sync and no
  unverified e-mail to trust. Change of e-mail in the panel stays a follow-up (ROADMAP.md).
- **Reversed in part (2026-12-09, D-ACCOUNT-6):** an admin renames another user in the panel. The own name
  still changes only with the CLI.

### D-ACCOUNT-2 — SMTP moves to core

- `framework/mail.py` (backend: `web` and `cron`) reads `core/smtp_*`. If `core/smtp_host` is empty it
  reads the legacy `app_monitor/alerts/smtp_*` through `legacy_paths` declared in `core/system.json`
  (the framework reads the declaration and names no module).
- **One complete relay, never mixed** (SEC-9): `core/smtp_host` set means every field comes from
  `core/smtp_*`, port 587 default included; else every field comes from the legacy paths. A legacy
  password never goes to a core host.
- **No copy, no migration.** The toolbox `email_send` tool reads `core/smtp_*` at any later time, so a
  copied relay would reach it. The legacy relay stays backend-only. An operator who wants the toolbox to use
  a relay sets `core/smtp_*` on purpose. The toolbox keeps its own sender and the same keys.
- Account mail needs **verified TLS** (default SSL context; STARTTLS, or implicit TLS on port 465) and
  fails closed if the relay offers none. Alerts from the legacy relay keep `alerts/smtp_tls`; the core
  relay and all account mail ignore it.
- The legacy paths are deprecated for one release (CODE-5); ROADMAP.md has the removal row.

### D-ACCOUNT-3 — Audit from structured logs, no table

- One JSON log line per event (logger `agento.account_audit`): `event`, `user_id`, `actor_user_id`.
  Events: `password_changed`, `password_reset_requested`, `password_reset_done`, `invite_sent`,
  `invite_revoked`, `invite_accepted`, `roles_bulk_assigned`. No e-mail, token, password or IP (SEC-4, SEC-6).
- No audit table and no event class: no consumer needs them (EVT-1). Add one when a consumer does.

### D-ACCOUNT-4 — SEC-10 exception: the one-time token is in the URL fragment

**Status: accepted by the owner (2026-12-12)**, together with the HTML part of the account mail (the same link
as the whole `<a href>` and as visible text, D-MAIL-1). It is listed in
[zero-trust.md](docs/architecture/zero-trust.md#known-exceptions-and-debt) with the same status.

- RULES.md SEC-10 says no one-time code in a URL. An e-mail link must carry the code, so the link is
  `<core/public_url>/reset#<token>` or `/invite#<token>`.
- Why a fragment: the browser never sends it to `proxy` or `web`, so it is in no access log, no proxy log
  and no `Referer`.
- Controls: a router loader reads the token into memory and clears it with `history.replaceState` on load,
  before any form shows; the token goes only in a POST body; it is single use (an atomic UPDATE); reset
  lives 1 h and invite 7 days; the database keeps only the SHA-256; a new token ends the old one;
  `core/public_url` must be an `https://` origin equal to the trusted panel origin, else no account mail is
  sent (`MAIL_NOT_CONFIGURED`). A refused token counts against the client-address bucket.
- Residual risk: the mail itself holds the token, and a browser extension or the browser history before
  `replaceState` can see it. The owner accepts or rejects this risk.
- The HTML part carries the same link only as the whole `href` of an `<a>` and as visible fallback
  text (D-MAIL-1).

### D-MAIL-1 — Account mail branding is a checked layout, not a hook

- The invite and reset mails are `multipart/alternative`: plain text plus HTML. The HTML comes from a
  **layout file** (built-in `framework/access/templates/account_mail.html`, or the one the last enabled
  module declares in `di.json` `mail_templates.account`) and the words from the `panel` i18n keys `mail.*`.
- Why not a `mail_compose_before` event with a mutable message: the message holds the token link and the
  address, so every observer would see both and could copy them out (a BCC, a header) — EVT-3, SEC-4. A
  layout is data that the framework renders.
- The layout is checked on the parsed HTML with a random per-check sentinel per placeholder: `${link}` only
  as the whole `href` of an `<a>` in `<body>` or as visible text; an allow-list of elements and attributes;
  no CSS fetch (`url(`, `@import`, …); then the mail carries a **canonical re-serialization** of what was
  checked (comments dropped), so a parser differential cannot add markup the check did not see.
- `string.Template` with braced placeholders only (`$$` for `$`), every value HTML-escaped; no new
  dependency (SEC-11). The logo is an inline `cid:logo` image (remote images are blocked by default in
  several clients, `data:` images are dropped by Gmail and Outlook).
- A bad layout at send time falls back to the built-in one and logs the reason (no content): the token row
  has already committed, so composing must not fail.
- `mail_send_after` / `mail_send_fail_after` and the `account_*_after` events carry ids only.

### D-ACCOUNT-5 — `password` on the old admin routes stays one release

- `password` on `POST /api/admin/users` and `PATCH /api/admin/users/<id>` is deprecated, kept for one
  release (CODE-5). The panel never sends it: an admin never knows a password and uses invite and the reset link.
  CLI `user:password` stays (bootstrap with no SMTP).
- ROADMAP.md has the removal row. The owner may remove the field at once.
- **Reversed in part (2026-12-09, D-ACCOUNT-6):** `password` on `PATCH /api/admin/users/<id>` is no longer
  deprecated: the panel sends it, confirmed with the admin's own password. Only `password` on the POST
  create stays deprecated.

### D-ACCOUNT-6 — An admin edits another user, confirmed with their own password

Owner (2026-12-09) asked for an edit of another user's login name and password in the panel, as in
Magento: the admin types their own password to save.

- `PATCH /api/admin/users/<id>` (leaf `admin.users.edit`) takes `username`, `password`, `role`, `is_active`
  and `current_password`. A new name or password needs an **admin** actor (a role with the leaf is not
  enough: whoever holds an account's password or mailbox holds its per-user rights, which no role check
  bounds, SEC-7) and the actor's own password, checked under the row lock. A `current_password` that is
  sent is checked also on a role-only edit.
- The own account is refused (`SELF_EDIT`): the own password changes on the Profile page, with the old one.
- A rename or a new password ends the user's sessions and miniapp launches; a rename also ends the links
  mailed to the old name. The same name is no change.
- Each check of the admin's password counts in one throttle per account (`password:<id>`), shared with the
  Profile password change, apart from the login throttle (SEC-12).
- Audit lines `user_renamed` and `password_set_by_admin` (D-ACCOUNT-3 shape: no name, no password).

---

## 2026-11-30 — Panel credential registration (D-CRED-REGISTER-1, AG-90)

Owner (Marcin Klauza, 2026-11-30): add a credential from the panel (OAuth and API key; JWT stays
in the CLI), new leaf `admin.credentials.create`, a taken label is refused, priority range 0–1000.

- **The API key goes through the cron worker.** `web` loads no harness module, so it cannot call
  `register_from_secret`. `web` only encrypts the key into `code_box` (as it does for an OAuth
  code); the worker decrypts it once, calls the module, and saves through the same store function
  as `credential:register`. No answer carries the key.
- **A new-credential login has `credential_id NULL`.** The row carries `scope`, `label`, `mode`
  and `priority`; the worker makes the `credential` row after the login succeeds, so a failed or
  cancelled login leaves no credential. The lock anchor of such a login is its own row (a re-login
  locks its credential row first). `mark_stale` runs in two transactions, so no transaction holds a
  credential lock and then writes a new-credential login row. The order stays one row-lock order.
- **There is a CHECK.** Spike A1 on MySQL 8.0.45: a CHECK is accepted on a column that is in an FK
  with `ON DELETE CASCADE`. `chk_credential_login_target` allows only `credential_id` (re-login),
  or `scope` and `label` together (new credential). The column `conflict_credential_id` has no FK,
  because an FK write would lock a second credential row.
- **One priority range, 0–1000,** in the store function, for the CLI and the panel. The prod
  check of existing priorities was not done (owner approved without it).

---

## 2026-11-24 — Tool labels and catalog (D-TOOL-LABELS-1)

The tool labels PRD (owner, 2026-11-23: one shared catalog, admin
editing, reusable labels, three fixed risk labels, no `--exclude-tools`, the stub stays
`{"ok": true}`, two red warnings for admins only). Owner, 2026-11-24: the transitional path for
direct MCP servers now, the toolbox gateway later; `job:set-runtime --no-test` removed. An admin
classifies every MCP tool with labels; the panel warns about a *lethal trifecta* (a run that can
read private data, read untrusted content and send data out); `agento run --stub-tools <label>`
stubs a group of tools.

- **Tool identity is the source plus the exact name** (`module:<module>`, `tool_name`, binary
  collation). A tool name is unique across modules today, but a label override, a review and a
  test policy are keyed by `<module>/<tool>`, so a retired tool's override never covers another
  module's tool of the same name.
- **Effective labels = manifest defaults ⊕ admin overrides.** An override row is an explicit
  `add` or `remove`; the catalog sync never deletes rows, so overrides survive a disable, an
  absence and a rediscovery. An **in-tree** module's manifest `labels` count in full. An
  **out-of-tree** module contributes only `stub-in-test`: its risk labels come from the admin, so a
  third-party manifest cannot hide its own risk. The four built-in definitions cannot be renamed or
  deleted; their assignments can be edited.
- **A changed contract sends the tool back to review.** `contract_hash` covers the source, name,
  description, toolset, `requires`, default labels, the tool's schema lock
  (`tool-contracts.json`, written by `npm run contracts:update` and guarded by a vitest; the
  module `version` for a module with no lock) and the module's review fingerprint (hashes of the
  `system.json` fields flagged `review_fingerprint`, which name the remote system). A sync that
  changes the hash also bumps `revision`, so an admin cannot approve a contract they did not see
  (409). The sync runs off the claim path: in `setup:upgrade`, after `module:enable|disable`, and
  every minute from cron (`tool:sync-catalog`). The GitHub and Bitbucket API base URLs are
  hard-coded in the toolbox, so they are not in a fingerprint.
- **A test policy is resolved once, before the execution mint** (PRD §7). The public input stays
  `{"stub": [...], "real": [...]}` plus `--stub-tools`. At the claim the consumer reads one label
  snapshot (one statement), resolves the v2 policy (`stub`, `real`, `stub_labels`, `unstub`,
  `known`), writes it to `job.test_config` and to the capability. Children and retries copy it and
  never resolve it again, so a label edit during a run applies to the next run only.
- **The dispatcher checks the list, it never decides a stub.** The consumer's manifests can be
  older than the toolbox's per-session module scan (a busy consumer does not reload). So a call
  whose `<module>/<tool>` is not in `known`, or whose tool got a `stub-in-test` default after the
  resolution, is refused (`denied`, `test policy does not cover <name>; start a new run`), never
  run for real. A policy that does not validate is refused too (`invalid test policy`).
- **`--test` stays compatible, and each mixed-version order fails closed.** The capability stores
  the v2 policy in the envelope `["agento-test-policy", 2, {…}]`; a toolbox from before v2 refuses
  any array, so it refuses the session. The job row keeps the plain object, so a rolled-back
  consumer reads a dict, not `None` (a production run with the SSH key). A legacy `{stub, real}`
  capability minted before the upgrade keeps today's behaviour. The rollback runbook starts with
  `AGENTO_TEST_MODE_ENABLED=0` (docs/cli/run.md).
- **The assessment is frozen at the job claim, over the toolbox gate.** Its input is the view's
  tools after `is_enabled` and `requires`, minus the tools the dispatcher rule stubs or refuses
  for the run's policy. It is stored on `execution.tool_risk` (the `conversation` module) and
  later label edits do not change it. A toolbox module-load failure only removes tools, so the
  assessment can over-warn, never miss a trifecta. A tool its module marks
  `availability: "conditional"` gives `"possible"`. An interactive `agento run` has no
  execution row, so it has no assessment. Warnings and labels are admin only on the server;
  labels grant and deny nothing.
- **Direct MCP servers are detected per harness, not proxied.** *Reversed 2026-12-01 (D-MCP-GW-1): they are removed and a run with one does not start.* An entry of the run's written
  MCP config that is not the toolbox endpoint (by URL, never by name) bypasses the toolbox: no
  capability, no `is_enabled`, no audit row, no stub. Each harness reports them through the
  optional `WorkspaceAdapter.direct_mcp_servers`, after the workspace is written; the
  assessment then shows `coverage: "incomplete"` with their names, and `--stub-tools` refuses the
  run. `--test` alone keeps its old scope (the toolbox tools only).
- **The toolbox-managed MCP gateway is deferred** (owner 2026-11-24, "transitional now, gateway
  later"): it is a ROADMAP.md item with its own PRD.
- **No events.** The classification write, the review transition and the label registry have no
  independent observer: the panel, the resolution and the assessment read the catalog directly
  (EVT-1). The assessment is run metadata on the existing `execution` row.

## 2026-11-24 — Panel languages: catalogs, account language, error codes (proposals)

These four choices are **proposals**. They stay proposals until the owner approves them.

- **No i18n library, on the server or in the panel (SEC-11, CODE-1).** A message is a text with
  `{param}` holes or a plural object, and the browser's `Intl.PluralRules` and `Intl.NumberFormat`
  select and format. The loader (`framework/i18n`) is JSON reads and three dict merges. A library
  (i18next, FormatJS, Babel, gettext) adds a dependency and a second message grammar for what the
  platform already does, and the panel's entry chunk has a 120 kB budget. Cost: no ICU `select`,
  no nested plural, no date pattern in a message. Add a library when a real text needs one.
- **Derived keys, not keys in the manifests (CODE-5).** A `system.json` label or an `acl.json`
  title stays plain English text, and its key is computed (`config.<path>.label`, `acl.<id>`). The
  other way, a `label_key` in each manifest, changes two manifest schemas, every module, and every
  extension that exists, for no gain: the field path and the ACL id are already stable and
  unique. Cost: a renamed field path loses its translation, as it loses its stored value.
- **The account language backfill is a `setup:upgrade` step, not a data patch (D16, MOD-3).**
  `backfill_ui_locale` gives each account with no language the instance language, after the SQL
  migrations. That value depends on the enabled modules (the language registry) and on config. A
  data patch is frozen and must not read either. The step is idempotent (`WHERE ui_locale IS
  NULL`), does not run with `--dry-run`, and uses the same function as `create_user`
  (`i18n.account_language`), so the two cannot disagree. A config read that fails stops the
  upgrade; it does not store a guess.
- **`GET /api/panel/bootstrap` reuses the `auth="login"` exemption.** The sign-in screen needs its
  language before a session exists. The route is in `api.ROUTES`, and `route_rules` still refuses
  `auth: "login"` and `acl: "anonymous"` in a manifest, so no module gets an open route. The answer
  is a fixed list of keys (`i18n.LOGIN_KEYS`) and the language tag. The full catalog needs a
  session, because it names the enabled modules and their config fields. A new `auth` value for
  this one route was not chosen: one more auth mode is one more branch in the dispatcher to keep
  correct.

Also decided in the same change:

- **Every refusal has a `code`, and the panel never shows the server's text.** The English `error`
  text and each HTTP status are unchanged, so the CLI and API clients see no difference. A class
  guard (`tests/unit/test_refusal_contract.py`) reads the source of every file that answers the
  panel. The `scheduler` module's lower-case codes shipped before the contract and stay.
- **`Sec12` owns the security headers; one route is revalidated.** `Sec12` sets
  `Cache-Control: no-store`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`
  on every answer, and drops a value that a handler gives for one of these names. The catalog
  route needs `private, max-age=0` with its `ETag`, so there is one narrow exception: a route with
  `Route.revalidates` gets that `Cache-Control` value on its 200 and 304 answers. `Sec12` writes
  the value; the handler gives only the `ETag`. The flag is code-only, as `auth="login"`:
  `routes_registry` never sets it from a manifest, and only `GET /api/panel/i18n/<tag>` has it.
  Where each invariant is enforced (SEC-9): `nosniff` and `no-referrer` on every answer, and
  `no-store` on every answer but the catalog's 200 and 304, in `server._secured`; a refusal of the
  catalog route (401, 404, 429, 503) is `no-store` by the status check in `RegexRoute.handle`.
  `test_no_handler_header_replaces_a_security_header` and
  `test_only_the_catalog_route_is_revalidated_and_no_manifest_can_declare_it` guard both.
- **The anonymous bootstrap has its own version.** `version` of `GET /api/panel/bootstrap` is the
  hash of the sign-in texts it answers, not the version of the whole catalog. The catalog version
  changes with every private module text and override, so it told a caller with no session that
  two deployments differ in what they have installed (SEC-7).
- **`display: null` no longer means the browser's locale.** The 2026-10-05 entry says that with
  `admin` disabled the panel falls back to `toLocaleString()`. Since the panel has a language, it
  uses the shipped display settings there: the date format follows the active panel language, and
  the time zone is the browser's.
- **A 304 has no `Content-Length`.** `web` sent `Content-Length: 0` on the catalog's 304; a length
  on a 304 must equal that of the 200 answer (RFC 9110 §8.6), so `server._write` sends none.
- **The limiter's 503 is a coded refusal.** A limiter that cannot count answers
  `{"error": "service unavailable", "code": "SERVICE_UNAVAILABLE"}` through `api.error`, on every
  path, where it sent a plain-text body before. The status is unchanged.
- **A translation with no English source in JSON takes no `{param}`.** The English text of
  `nav.<route path>`, `joblink` and `limit.<label>` is in the panel descriptor or in the harness
  code, and the panel gives these keys no params. The rule has no list of key families: a key
  with no English source is checked against a source with no hole (`i18n.translation_error`, one
  function for `module:validate` and for the loader). A new derived family is closed by default.
- **The catalog snapshot opens only regular files.** `web` composes the snapshot at start from
  `module.json`, its companion manifests and the owner module's `config.json`, not only from
  catalog files. `module_loader` (`module.json`, `_read_json`) and
  `config_resolver.read_config_defaults` now skip a path that is not a regular file, as the
  catalog reader does: a named pipe there made `web` wait with no end before sign-in.
- **One reader for every file of the catalog loader and validator, with containment.** A file
  that `i18n.json` names was checked for containment; `i18n.json` itself, `system.json` and
  `acl.json` were opened at fixed names with no check, so a link at one of those names served
  text from outside the module (SEC-5). `i18n._json(root, relative)` is now the only reader: it
  resolves the module directory first (a linked `app/code/<name>` or a PyPI package directory is
  the module directory), then the file, and reads only a regular file inside that directory.
- **The session's display settings read no file.** `display_settings()` read module status, the
  module schemas and `config.json` for each session answer. `web` now reads the options and the
  file defaults of the two fields once at start (`api.display_schema`, installed beside the
  catalogs) and reads ENV and the default-scope rows per request. Enablement of `admin` is still
  read per request from `app/etc/modules.json` (2026-10-05, "as for `miniapps`"): a first form
  put it in the start snapshot and was withdrawn, because `module:disable` of a core module does
  not restart `web` by itself. `modules.json` is not a module file.
- **One enablement rule for the catalogs.** `web` gates routes and ACL by the directory name and
  `bootstrap` gates modules by the manifest name; both are base behaviour and stay. For texts and
  languages, `web` and a CLI process call one function, `i18n.enabled_manifests`: a module that
  `modules.json` disables by either name gives none. So no process stores a language that
  another does not serve.
- **A language save may name the catalog version, in `If-Match`.** The body of
  `PATCH /api/profile/locale` is exactly `{"ui_locale"}` (plan §3.4, PRD §5); a first form with
  `version` in the body was withdrawn. The header holds the catalog ETag; when it is not the served
  ETag of the language the account will show, the answer
  is 409 `CATALOG_CHANGED` and nothing is written. A `web` restart between the catalog GET and the
  save no longer leaves the account on texts the screen does not hold.
- **The scheduler's `_refuse` calls `api.error`.** It built its own body, and the refusal guard
  named it as a second serializer. Its lower-case codes, statuses and texts are the same.
- **The module name is the namespace, from one function.** The framework has two module identities:
  the directory name (routes, ACL, `module_dirs_by_name`) and the manifest `name` (`ModuleManifest`,
  enablement, the config schema). The catalog loader used the second and the validator the first.
  `i18n.module_name` (manifest `name`, else the directory name) now serves both and the derived
  `module.title`. A validator rule "the name must equal the directory" was not added: no other
  part of the framework has it, and it would refuse modules that are valid today. The Roles
  answer maps the ACL owner (a directory name) to the namespace with `Catalogs.namespaces`; the
  ACL ids are not changed.
- **The start snapshots read the `admin` files with the contained reader and check the defaults.**
  `read_config_defaults` follows a link out of the module and does no schema check. That is correct
  for the config resolver, which checks at the point of use, so it is not changed. A default the
  schema does not allow is dropped with a log line that shows no value.
- **No base reader fails more open than before.** `read_module_status` is the base text again: a
  present `modules.json` that is not a JSON object stops the composition, as on the base. A first
  form turned it into "all enabled". `module_loader._read_json` again raises for JSON nested too
  deep and for bytes that are not UTF-8. The one change kept in the base readers is `is_file()`
  before a read, so a pipe is not opened.
- **The contained reader has three states: absent, unusable, data.** An entry that is present but
  is not a regular file inside the module is one `i18n skip` log line in the loader, for every
  file it reads. `module:validate` has an error only for `i18n.json` and the files it names. It
  has none for `module.json`, `system.json`, `acl.json` and `config.json`: the base readers
  accept a link out of the module, and an error would fail `setup:upgrade` for a deployment that
  works on the base (CODE-5).
- **`api.error` has an `extra` slot.** A scheduler upload refusal keeps its shipped code `upload`
  and adds `reason` (the `UploadError` code) and `params`, so the panel can show the cause and the
  limit. A second code vocabulary for the scheduler was not added.

---

## 2026-11-23 — Jobs grid: search and sort in SQL, a narrow search index

- **The jobs grid pages, searches and sorts in MySQL**, not in the browser. The browser held 50
  rows, so its search missed every older job. `web/grid.py` checks the query; each route keeps its
  own sort-key → SQL map, so the helper builds no SQL and a new grid reuses it as is.
- **Search keeps the panel's old meaning**: a literal, case-insensitive substring of
  `id type status view reference` (`CONCAT_WS … COLLATE utf8mb4_0900_ai_ci LIKE … ESCAPE`). One
  change is deliberate: the collation also folds accents (`zolc` finds `żółć`), which the old
  browser search did not. A
  `FULLTEXT` index was refused: it matches words, not substrings, so `G-7` would not find `AG-7`.
- **Migration 059 adds `idx_job_search (type, status, agent_view_id, reference_id, id)`**, and a
  search sorted by id, type, status, view or reference FORCE-INDEXes it (owner's choice,
  2026-11-23). A search sorted by another column (duration, a time, tokens) needs that column, so
  it reads the rows without the hint (about 1 s for a broad search on 500 000 rows). On 500 000 realistic rows (about
  2.8 KB each) with a 128 MB buffer pool, a search read the wide rows in 0.6–15 s; on the narrow
  index it takes 0.2–0.5 s. `id` is named in the index although InnoDB appends it: MySQL treats an
  expression over `j.id` as covered only when `id` is a named part. The optimizer does not choose
  the index on its own, so the hint is needed.
- **A sort the index does not cover** (duration, tokens, timestamps) stays at about 0.5–1 s at
  500 000 jobs. Accepted; job retention is the bound (ROADMAP.md).
- **The total**: the window `COUNT(*) OVER ()` in the inner, id-only query for a search;
  `offset + rows` when the page is short; otherwise one `COUNT(*)`.

---

## 2026-11-18 — Schedule files: a content-derived key, one remover (AG-87)

- **Staging is the framework's** (`framework/uploads.py`), with an owner segment
  (`t<conversation>` | `s<schedule>`). The scheduler already lists `conversation` in `sequence`,
  so MOD-1 did not force the move; staging is mechanism two modules need (one fd-discipline), and
  the framework's run preparation already reads that tree. The size cap is `core/uploads/max_bytes`
  with no data patch: the upload feature was not released, so no deployment holds the old path.
- **The key is made from the content**: `s<id>-<12 hex of the SHA-1 of every "<from>\t<as>"
  line>`. A version counter (`s<id>v<n>`) starts again when the set is emptied and filled, and
  delivery is done once per key, by NAME — so a key used again with the same names would give a
  run the old bytes. A `from` holds a random 128-bit upload id: the same mapping gives the same
  key (no new copy), any other mapping gives a new directory.
- **The sweep is the only remover** of a staged schedule file (`scheduler:sweep-uploads`): old,
  not named by the row, not named by an open job. `on_delete` removes nothing, because an
  `rmtree` inside a transaction that can still roll back leaves a live row that names missing
  files. One rule then covers a replaced set, a deleted schedule, an abandoned form and the
  draft bucket.
- **A new schedule stages to a per-user draft bucket** (`s0`), and the create COPIES the bytes to
  `s<new id>` before its commit. The descriptor never names the draft bucket, so no schedule's
  files depend on a tree that every user's abandoned forms share.

---

## 2026-11-18 — Composer files: two trees, a DB claim, a vendor-free job column (AG-87)

- **Nothing is ever moved.** A staged file is COPIED into the thread at run preparation.
  A move would put a filesystem rename inside the message's transaction, where a partial
  failure cannot be rolled back, and would stop two messages naming the same file.
- **The claim is a pure DB write**, under one named lock per conversation (`cv_up:<id>`) that
  the sweep also takes. That one lock is what makes "is this file still needed?" answerable:
  without it the sweep and a submission race between the directory read and the commit. An
  earlier design quarantined expired dirs instead; it only moved the window.
- **`job.attachments` is a framework column holding a vendor-free descriptor**
  (`{key, files:[{from, as}]}`), not a foreign key into `message`. The framework must never
  read a module's table to prepare a run (MOD-1), and the descriptor is self-contained.
- **The delivered directory decides.** Delivery is skipped when the destination already holds
  every name, and only then are the sources read. That is what makes a retry and a
  regeneration work after the staging copies are swept — the thread's own copy is the
  durable one, and `regenerate` copies the descriptor verbatim, `key` included.
- **Multipart is parsed with the stdlib** (`email.parser` over a re-headed body). One route
  takes one file; a parser dependency for that is not worth the supply chain (SEC-11).
- **A retry of a failed turn re-asks the MESSAGE, not its text.** Re-posting the content was
  the sibling path that silently dropped the turn's files (CLS-1).

---

## 2026-11-12 — Editable agent schedules: RRULE, a framework tick, schedule = channel (AG-67)

- **RRULE (python-dateutil) over cron and APScheduler.** A schedule needs a start, an end, a
  count, a time zone and DST rules that a user can edit in the panel. Cron has no start,
  end or zone. APScheduler would add a second job store beside the `job` queue.
- **The generic `schedule` table, the engine and the `scheduler:tick` are framework
  mechanism** (`framework/schedule/`, migration 056). Modules give meaning through di.json
  `schedule_sources` (PLC-1). The migration is vendor-free: legacy rows keep `cron`/`todo`
  until `jira_periodic_tasks` converts them.
- **Evaluation is bounded.** dateutil checks `UNTIL` only on a candidate, so a rule with no
  occurrence scans to year 9999 (1.5–5.5 s measured). `validate()` therefore runs in a child
  process with a 2 s deadline (`too_complex`). A validated rule repeats within one 400-year
  cycle, so the tick evaluates it in-process. The tick keeps an `anchor_local` cursor (the
  last scheduled occurrence, naive local time); any write that changes the timing clears it.
- **A schedule is a channel.** Its runs share one conversation (`schedule:<id>`), which the
  owner and the members of the schedule may read through the optional conversation seam
  (`conversation_owner`, `conversation_access`, `shared_thread_ids`;
  docs/architecture/conversation-access.md).
- **Owner (D-11, OP-1, OP-2).** A tool's schedule belongs to the calling job's checked
  `account` user, else to the caller view. Tool reach is own view AND (own view owns it OR
  the job's user owns it), with `=`, never `<=>`. There is no admin limit.
- **Rights are per row**, so every scheduler route is `acl: self`. `scheduler/src/rights.py`
  is the only module file that reads panel leaves, and the leaf guard exempts it by path:
  the leaf depends on the row's group (mine, agent, user), which a route `acl` cannot express.
- **The Node tools check RRULE syntax only (S-3).** They write `next_fire_at = NULL`; the
  Python engine in the tick is the only evaluator. Shared vectors
  (`tests/fixtures/scheduler/rrule_vectors.json`) prove Node never refuses what Python accepts.
  A tool delete is soft (`deleted_at`); the tick finalizes it, so the toolbox has no DELETE grant.
- **`cron_expr` stays for one release** (ROADMAP).

## 2026-11-12 — No cron compat for Jira periodic tasks (AG-67)

Owner, PRD §10.5 "No compat path (as in AG-83)", settled S-6. A waiver of CODE-5.
`jira_periodic_tasks/frequency_map` accepts only RRULE.

- **Migrates:** the data patch `ConvertFrequencyMapToRrule` converts the stored map values in
  every scope and the legacy schedule rows (`source='jira_periodic'`, `owner_agent_view_id`,
  an RRULE, `starts_at` = the creation date, the default zone). A row with no view, or one it
  cannot convert, is disabled with `last_error`.
- **Stops the upgrade:** the check `frequency_map_rrule` stops `setup:upgrade` before any
  change while a value, or an enabled row that has a view, has no RRULE twin.
- **Does not migrate:** a cron value in `CONFIG__JIRA_PERIODIC_TASKS__FREQUENCY_MAP`. Sync
  skips it with the ERROR line "…is not an RRULE; cron is no longer accepted (AG-67)".
- **Stays:** `publish jira-cron` for a manual run. The crontab renderer no longer reads
  `schedule`; `scheduler:tick` fires the rows.

## 2026-11-12 — The message author is the requester (AG-67)

A turn's job is published with `user:<message.author_user_id>` (ACCOUNT trust), never with
the conversation's owner. A NULL author (the poster was deleted before publication, a legacy
channel message, no row) publishes with no requester; there is no fallback to the owner
(SEC-7, SEC-9). Migration `conversation/009_message_author.sql` adds the column (FK SET NULL)
and backfills the user rows of panel conversations from their owner, who was the only poster
the old code recorded. Behaviour change: a reply in a Jira or Outlook thread carries
`user:<poster>` instead of `user:None`, and an admin's post in another user's panel
conversation carries the admin, not the owner.

## 2026-11-06 — Remove the tool `user` argument at once (AG-83)

22 tools took `user`, an email the model typed, logged it as the caller and (in `email_send`)
used it as `Reply-To`. The capability already gives the verified caller (`actor`, `subject_id`,
`agent_view_id`, `job_id`), and `tool_invocation` stores it.

- **The logger writes the caller, not the tools.** `createScopedLogger(agentViewMeta, caller)`
  puts `[actor=… subject=… job=…]` on every `toolbox_mcp.log` line, from the session's
  `authContext`. A tool cannot log a wrong identity, and a third-party tool gets it free.
- **No compatibility form (CODE-5 waived).** The old form is an identity that the agent supplies
  and a `Reply-To` that the agent controls, against SEC-7 (scope from a trusted source). The
  dispatcher checks arguments strictly, so a caller that still sends `user` gets
  `invalid_arguments`. Owner, 2026-11-06: "i want the most clear solution. i dont want any
  wastes, or dead code or leaftover bc sb may be still using it. we will make sure in our child
  projects that nobody is sending this user parameter to tool call."
- **`Reply-To` from `core/smtp_reply_to`**, empty by default. A value that is not one email
  refuses the send (fail closed).
- **No email identity in the log.** The Outlook mailbox is a module field, is shared in routed
  mode, and many views have none; the agent_view id and the capability subject identify the
  caller exactly.

---

## 2026-11-06 — Persistent HOME: copy only the resumed session; retention of run and thread dirs (D-PHOME-1)

Since 1.0 every run dir got a full copy of `state/<persistent path>`: about 870 MB per run and
33 GB a day on one deployment, and run dirs were never removed.

- **Copy-in takes only the sessions the run may resume**: the line's last session and, on a
  retry, the job's own, each with its sidecar dir of the same stem. The consumer resolves them
  before it builds the run dir. A harness with no `session_file` keeps the full copy: the
  framework cannot tell its sessions apart.
- **Copy-back writes a moved session to its original path** in `state/`, not to the run's cwd
  bucket, so two turns keep one copy of a session. Writes are atomic (temp file + `os.replace`)
  and never go through a link. Then the copied paths are dropped from the run dir, but only when
  copy-back had no conflict: a run dir is never the only copy of a session.
- **`state/` is the session store of record and is never pruned.** An old thread still resumes;
  only the temporary files its session refers to may be gone. Retention of `state/` is a
  ROADMAP item.
- **`artifacts:prune` (nightly, `core/artifacts/retention_days`, default 30)** removes a run dir
  whose job ended N days ago (copy-back first; a dir `state/` cannot take is kept) and a thread
  dir whose thread has no open job and whose last job ended N days ago. The thread dir goes
  under the thread row `FOR UPDATE` lock on a READ COMMITTED connection, so a job that a
  publisher committed during the lock wait is seen. A run dir of a job goes under that job's
  row lock (`FOR UPDATE OF j`, one row at a time), with the status read again under it, so a
  retry that reopened the job keeps its dir. A run dir with no row takes no lock: a job id is
  never reused.
- **A run dir with no job row** (e2e, a deleted row) has no known session id: a file whose
  name `state/` already holds is saved only as an exact copy of one such file, else the dir is
  kept for an operator. Candidates are read in batches of 500, so memory does not grow with the
  number of run dirs.
- **No data patch cleans the old copies**: the first `artifacts:prune` after the upgrade does it.

## 2026-10-29 — Test runs (D-TEST-RUN-1)

AG-79. Owner: Piotr Grzywocz, 2026-10-30 (`--test` with a JSON of the tools to stub or run, per
job; the test framework owns the configuration; `sensitive` stays as the module default, with no
scoped override; a plain success stub; an audit marker; never the SSH private key; off unless
`AGENTO_TEST_MODE_ENABLED=1`, and a refused test job fails). A test run
lets an evaluation run the agent without side effects in the tools that act outside the system.

- **The test framework owns the configuration.** Agento gets the result for one job as JSON,
  `{"stub": [...], "real": [...]}` (`agento run --test`, `job:set-runtime --test`), validated by
  `framework/test_run.py`. An unknown key, an undeclared tool or a tool in both lists is an
  error, so a newer option never silently does nothing. The JSON travels in argv, so it must
  never carry a secret.
- **It travels on the run's capability** (`toolbox_capability.test_config`), copied from
  `job.test_config` (or the `--test` value) by the backend at the mint. The toolbox reads it
  from the row on every call, never from an argument (SEC-7). Only an `mcp_job` or
  `mcp_interactive` capability may carry it. A stored value that does not parse refuses the
  capability.
- **Test mode is off unless the deployment sets `AGENTO_TEST_MODE_ENABLED=1`** in the cron
  container (the dev compose does; production must not). `issue_capability`, the one mint both
  `agento run` and a job pass, refuses a test config otherwise, so a `test_config` written
  straight into the DB is refused too; the job fails at its start with a plain `ValueError`
  (non-retryable), so it never runs for real. The CLI refuses `--test` early. An env var, not
  `core_config_data`: a panel admin can change config, only a deploy can change the env.
- **It sits beside the auth context v1, not in it.** It changes what a call does, not who may make
  it, so `deriveAuthContext`, its Python twin and `auth_context_v1.json` do not change.
- **Which tools are stubbed.** A tool in `real` runs; a tool in `stub` is stubbed; a tool in
  neither is stubbed when its module marks it `tools/<name>/sensitive: "1"` in `config.json`.
  `sensitive` is a property of the tool, so there is no scoped (DB or CLI) override; a core
  module must state it for every tool (`module:validate`). This is not a security gate:
  `is_enabled` still decides whether a tool is callable (TBX-2), and a test run still checks it,
  the ceiling and the arguments before the stub.
  - *Reversed 2026-11-24 (D-TOOL-LABELS-1):* `sensitive` is replaced by the `stub-in-test`
    label, which an admin may edit (PRD 2026-11-23; owner 2026-11-24). In-tree modules keep
    their `sensitive` keys for one minor release as a compatibility mirror (ROADMAP.md).
- **The stub is one fixed success** (`{"ok": true}`), with no sign that the call was not made,
  so the agent acts as in a real run. A tool that returns data the agent needs next (an id)
  gets nothing useful; the evaluation reads the audit instead.
- **The audit row carries `stubbed = 1`** when the stub answered; `outcome` stays `ok`, so the
  readers of `tool_invocation` need no change. Arguments are still stored as a digest only.
- **A job made from a test-run job is a test run** with the same config (`agent_run`,
  `schedule_followup`, the parent wake). Without this, a child would act for real.
- **Known limits.** The stub runs before the handler, so handler policy does not run (ROADMAP.md).
  A test run is one job and the jobs made from it, not a whole thread.
- **A test run never gets the SSH private key**, so it cannot push. It still has network and its
  harness credential: a test run is a test aid, not a sandbox.
- **2026-11-24: no command clears a test policy** (owner). `job:set-runtime --no-test` is
  removed, because clearing the policy lets a queued test job run with real tools and the SSH
  private key; a test job is cancelled, never converted. `--test` can still replace its policy.

## 2026-10-26 — Imported runs: a timeline in time order (D-CONV-BACKFILL-1)

PRD `prd_conversation_backfill.md` (D1–D14, approved by the owner 2026-10-26). `conversation:backfill`
writes old jobs' runs with their own times, so their events get high ids and old times.

- **The timeline is in time order `(created_at, id)`**, not id order. `created_at` keeps
  microseconds (migration 008); a tie is broken by id. The newest page's `newest_id` is the
  conversation's highest id, because the stream's cursor stays id order (`id > cursor`): a page
  cursor and a stream cursor are different things.
- **`last_pruned_event_id` is kept** beside the new pair `(last_pruned_at, last_pruned_at_id)`. A
  cursor whose event is gone has no time to compare, and the highest id removed is the only safe
  answer for it: a partial row dropped above it was not a prune.
- **The importer calls the live writers** (`link_execution`, the delta sink's new `write_on`, the
  finalizer) with an optional time, so no SQL for these tables is written twice. Its events keep
  `source_kind='delta'`, the same caps and the same ledger as a live run.
- **Retention `0` = keep for ever** and is the new default for `event_days` and `archived_days`:
  an imported history that the next prune deletes is not worth importing.

## 2026-10-22 — A channel's thread is its workspace (D-THREAD-1)

Plan §4, §6, §9 (AG-41). Status: every channel at once is the owner's (Marcin Klauza, 2026-10-22,
S3: "all channels must work at once"); a child of another view shown in its parent's thread is
S5. Insert-time assignment is a proposal (plan §15) for the owner's review of this branch.

- **A thread is the item a channel works on**, `(agent_view_id, sha1(ref))`: `jira:<KEY>`,
  `github:<ref>` / `bitbucket:<ref>` for both lanes of a PR, `conversation:<id>` for a panel
  conversation, else `default_ref()` (the source item or the job). Its jobs share one directory
  and run as lines (D-THREAD-3).
- **Every job gets its thread at insert** (`publisher.insert_job` and the Node inserts), not at
  claim: the thread row lock then orders the jobs of one thread by id, and a follow-up, a wake or
  a child copies `thread_id` from the job that made it. The claim gives a thread only to a row
  that some other INSERT left without one.
- **A conversation is 1:1 with its thread** (`conversation.thread_id`, unique). One path
  (`link_execution`) serves every job, so a child in another view lands in its parent's
  conversation. `conversation.external_key` is kept one release (ROADMAP.md).

## 2026-10-22 — One resume mechanism: the end of the line (D-THREAD-3)

Plan §5 (AG-41). Status: removing the conversation resume resolver is the owner's (S5, open
decision 1: "1. ok"); lines and keeping the deprecated seam one release are proposals (plan §15).

- **Before**, each channel had its own idea of the session to resume (the conversation module's
  `resume_session_resolver`, Jira none), so a wake and a new comment could fork a session.
- **Now** the claim picks one target for every job: the turn of its **line** that finished last
  and has a session (`threads.resolve_resume`), written to `job.resume_job_id`. A line is the
  depth-0 jobs of a thread, or one sub-agent and its continuations. A line runs one turn at a time:
  a later turn is deferred while an earlier one is open (`line_blocked`, `line_wait = 1`), so the
  finish order is the run order and the session stays linear.
- **Seams, not channel code:** `JobClaimBeforeEvent.fresh_session` (a module drops the target,
  D-FRESH-SESSION-1) and `detach_thread` (D-THREAD-4). The `resume_session_resolver` seam is
  deprecated: no shipped module registers it, and it is asked only for a job with no target
  (removal: ROADMAP.md).

## 2026-10-22 — An Outlook mail conversation is a thread only while thread read is on (D-THREAD-4)

Plan §6 (AG-41). Status: a proposal (plan §15, "§6 Outlook gating", "§6 `detach_thread` claim
re-check") for the owner's review; the directory exception after revocation is the owner's (S7,
D-THREAD-2).

- **Why a gate.** A resumed session holds the earlier turns of its thread. Jira, GitHub,
  Bitbucket and panel turns are readable with the channel's tools anyway; earlier mails are
  readable only through `outlook_list_thread`. So the poller puts a message into
  `outlook:conversation:<id>` only while that tool is effective for the view; else each message is
  its own thread, as before. The tool stays the single gate (no second switch).
- **Checked again at every claim.** The `outlook_thread_gate` observer, keyed on the thread and
  its view, sets `detach_thread` when the tool is off: the claim moves the job to its own default
  thread and clears its session before the line rules run. A gate that cannot be read defers the
  job (fail closed).
- **Open:** with the `outlook` module disabled no observer runs the gate (zero-trust.md, owner
  decision pending).

## 2026-10-22 — Thread directory: random key, one group, tool-owned downloads (D-THREAD-2)

Plan §7 (AG-41). Status: the random key with one group and the revocation exception are the
owner's (Marcin Klauza, 2026-10-22, S7: "a random key is enough protection, and the Outlook
revocation is a very large edge case"); the child in another view is S5. The `downloads/` layout
is a proposal (plan §15) for the owner's review of this branch.

- **Layout.** `/workspace/artifacts/_threads/<key>/` (2750 `agent:agento_thread`) holds `shared/`
  (2770, every run of the thread reads and writes) and `downloads/` (2750, the toolbox writes, runs
  read). cron makes them at each run (`artifacts_dir.prepare_thread_dir`, descriptor walk with
  `O_NOFOLLOW`, an owner check) and links `<run dir>/shared` to `shared/`. `agento run` has no
  job, so no thread and no link.
- **One group, a random key.** Every run gets `THREAD_GID` 19990 (`runner/uids.py`; the image
  adds `agent` to `agento_thread`). The key is 128 random bits and `_threads/` is 0711, so a run
  cannot list the threads. A run that has another thread's absolute path can open it. Per-thread
  groups would need a group per thread in the image or at run time; the owner judged the random
  key enough (S2, S7). Listed in zero-trust.md.
- **Revocation (S7).** After the Outlook gate detaches a job, the job gets a fresh `./shared`, but a
  run that kept the old absolute path still reaches the old dir while it is there. Accepted; the
  key bounds it.
- **A child in another view (S5)** joins its parent's thread, so it uses view A's thread dir. The
  operator's `subagent/allowed_agent_views` entry is the consent.
- **Why `downloads/` is apart from `shared/` (SEC-5).** The toolbox writes only through dirs that
  `agent` owns and no run can write: a run cannot plant a symlink on that path. The toolbox never
  writes under `shared/`. It makes its subdirs without a chmod (the setgid parent gives the group;
  the toolbox is not in it, so a chmod would drop the setgid bit), and its files 0640.
- **Jira** writes attachments to `downloads/jira/<KEY>/<id>_<name>` and skips a file that is there,
  so the turns of one issue fetch each attachment once. The FileManager writes into a `.part-*` dir
  and renames the conversion first and the file last: a file that is there is complete. Other
  toolbox writers keep the run dir.
- **Codes.** `_threads` starts with `_`, which `validate_code` refuses. The one write path in the
  framework (the `SeedWorkspace` patch) checks it; `build_artifacts_dir` refuses a code that starts
  with `_` or `.`, or has a separator, so a row no write path checked cannot name `_threads`.

## 2026-10-22 — Sub-agent lines, scope and the parent wake (D-SUBAGENT-LINE-1)

Plan §8 (AG-41; owner S6: "a checkbox to wake the parent ... we may wait on 5 parallel
sub-agents"). Status: the wake is the owner's (S6); the scope by line, the cap per line and the
dropped `type` filter are proposals (plan §15 lists §8.1 as one) for the owner's review of this
branch.

- **Scope by line, not by direct parent.** A caller reads and continues the jobs delegated from
  any job of its own line, in its thread. A wake turn and a later Jira turn are new jobs of the
  line, so they must reach the children an earlier turn started; the line is the trusted
  relationship (written only at insert) that survives resume. A sibling branch stays out.
- **Wake jobs are in scope, with no `type` filter.** The plan said `type = 'subagent'`. A child
  line's later turns include its wake (`followup`), whose output is that line's latest result,
  and the parent's wake prompt names it. Every job with a `parent_job_id` is a child's first job,
  a continuation or a wake, so dropping the filter widens nothing else. The cap still counts
  `subagent` jobs only.
- **The cap is per job at depth 0 and per line deeper.** A long Jira history must not use up a
  root's cap; a child line's cap bounds its wakes, so one parent holds at most `cap + cap²`
  delegated jobs whatever the number of root turns.
- **A wake is a `followup` with the key `subagent_wake:<id>`, published by an observer after the
  terminal commit.** No new event, no new table: the idempotency key makes two deciding observers
  publish one job, and the `pending` rule (a settled child with no wake yet) keeps an ancestor
  from waking early. "Due" and "woken" are one test (SUCCESS, a view, a reference, `wake_parent`
  on), and the observer checks every ancestor of the ending job, so a child that is never woken
  itself cannot strand its parent. A wake lost to a crash is a ROADMAP sweep.
- **Lock order of an insert with a parent: job, then thread** (as in the claim). Python
  `insert_job` locks the parent row `FOR SHARE` before the thread; the toolbox INSERT takes no
  lock of its own, and InnoDB checks its foreign keys in constraint-name order (`fk_job_parent`
  before `fk_job_thread`). `tests/integration/test_subagent_wake.py` proves both, with the
  reverse order as a deadlock control.

## 2026-10-22 — A fresh session in the same thread (D-FRESH-SESSION-1)

Owner request (AG-41): an operator may turn off session continuity per agent_view
(`jira/resume_session`, `jira_periodic_tasks/resume_session`). The framework seam is
`JobClaimBeforeEvent.fresh_session`; the module decides.

- **The job stays in its thread and line.** Unlike `detach_thread`, nothing moves: the turns keep
  their order and their shared directory; only the resume target is dropped (and the deprecated
  `resume_session_resolver` is not asked).
- **A retry still resumes its own crashed attempt, and `session_id` is not cleared.** That session
  is the job's own unfinished work, not the thread's history; the retry path (`_should_resume`)
  stays as it is.
- **The policy keys on the job's source and type, not on the thread** (as `OutlookThreadGate`
  does). The field is a choice about a module's own jobs, not a read gate on the thread: a
  sub-agent or another source's job in a Jira thread is not governed by it.

---

## 2026-10-21 — Nested sub-agents: `agent_run` / `agent_result` (D-SUBAGENT-1)

Settled by the owner's PRD (2026-10-21): `agent_run` is asynchronous and returns the child
`job_id` at once; a hard maximum of 3 levels (`sorry, max 3 nested subagents levels`); only the
direct parent reads a child (`job not found or not accessible`); outside a queued job both tools
fail; no copy of the parent's context; no cancel and no dedupe in the MVP; `agento run` unchanged.

- 2026-10-22: "only the direct parent reads a child" is replaced by the scope by line
  (D-SUBAGENT-LINE-1): a caller reads the children of any job of its own line, in its thread.

**Proposals, awaiting owner approval** (the owner may override each one):

- **Placement:** a new core module `subagent` (tools, job type, channel, workflow, config), so it
  can be disabled. `job.parent_job_id` and `job.depth` are framework columns.
- **Cross-view delegation needs a grant.** The own view is always allowed. Another view only when
  its code is in `subagent/allowed_agent_views` at the caller's scope. Empty = own view only; no
  `*` value (SEC-9). Unknown, inactive and not-allowed views give one error text (no existence
  oracle).
- **`agent_result.error` is `error_class` only.** `error_message` can quote CLI output (SEC-6) and
  stays admin-only.
- **Fan-out is bounded.** `subagent/max_children_per_job` (default 10) per parent, checked under
  the named lock `subagent:<parent>` (`GET_LOCK`; a `FOR UPDATE` row lock would need UPDATE on `job`
  for the toolbox DB user); a value that is not an integer >= 1 refuses (`agent_run is not
  configured`), never "no limit". Depth 3 is a code constant. A tree holds at most `N + N² + N³`
  `subagent` jobs. (2026-10-22: the parent wake adds at most as many `followup` wake jobs,
  outside the cap; see docs/modules/subagent.md "Limits".)
- **One Node job-insert path.** `src/agento/toolbox/job-enqueue.js` `enqueueJob` (dedupe, insert,
  `job.queued` outbox row; caller owns the transaction) is used by `schedule_followup` and
  `agent_run`, injected through `TOOLBOX_HELPERS`. The Python twin stays
  `publish_service.publish_job`.
- **A delegated job cannot schedule a follow-up.** `schedule_followup` refuses at `depth > 0`
  (`schedule_followup is not available in a delegated job`). A follow-up of a child would be a
  new root that delegates three more levels, or an uncounted extra child. So every non-root job
  is an `agent_run` child under the cap (2026-10-22: or a parent wake, one per job that
  delegated). Root jobs keep today's behaviour.
- **The ordinary dequeue selects only registered job types.** Before, a `TODO` row whose type
  was not registered failed in `Job.from_row` before the claim, and the same head row was picked
  again on each poll, so it stopped the queue. Now `DEQUEUE_SQL` filters
  `type IN (registered_job_types())`, read on each poll; such a row waits with no change and runs
  when its module is enabled again. `_try_dequeue(job_id)` (`agento e2e`) is unchanged.
- **Rejected:** parent, depth or caller view as tool arguments (the caller would choose its own
  place in the tree, SEC-7; the dispatcher's strict schema refuses them); a `*` allow-list value.
- **Deferred, not rejected:** see ROADMAP.md "Nested sub-agents — follow-ups".
- **No event for the child insert:** the insert is Node (EVT-2, same gap as `schedule_followup`);
  the `job.queued` outbox row is its announcement.

---

## 2026-10-20 — Runs may join operator-named host groups (D-RUN-GROUPS-1)

- **Problem:** since the runner split, each run is its own uid with no other group. A 0.17
  deployment that mounted a host directory for the agent (with `group_add` on `sandbox`) can
  read it but no longer write it.
- **Decision:** `AGENTO_RUN_GROUPS` (gids, comma-separated, in `docker/.env`) is added to every
  run's groups. Off unless set. The runner refuses gid 0, the `agent` gid (run dirs go back to
  it) and every gid from `RUN_UID_BASE` up (one run would reach another's dir), and does not
  start on a bad value.
- **Rejected:** inheriting the runner's `group_add` (implicit: a group added for another reason
  would reach every agent); per-uid host ACLs (256 entries per runner).
- **Cost:** runs share write access to whatever those groups can write. Run dirs stay private.

## 2026-10-15 — `credential:limits` renews an expired OAuth token

Owner, 2026-10-15: "implement 1st solution. We should be able to run service that would lease,
lock the credentail, refresh the token and then break the lease."

- **The second caller of the AG-65 refresh.** `credential:limits` takes the job's lease by id
  (`claim_credential_lease`), calls `refresh_credentials`, releases with the owner-checked
  release, and only then reads the limits. One TTL, `CLAIM_LEASE_TTL_SECONDS` (120 s), now in
  `credential_store.py` for both callers.
- **Expired only, not refresh-imminent.** A valid token already gives limits; refreshing earlier
  would spend single-use refresh tokens for nothing.
- **No `used_at` stamp.** The cron is not a run; the pool's LRU order must not move.
- **No poison or throttle from cron.** The consumer's handlers are job-bound (failover count,
  retry flags). A failed refresh is logged by class and left for the next job to classify.
- **No event.** The consumer's identical rotation dispatches none; `credential_refresh_after`
  is the interactive re-login's, with a secret-bearing payload (EVT-3 debt).

---

## 2026-10-15 — A pinned conversation is capped, and the owner list stays bounded (D-CONV-PIN-1)

The rail pins a thread to the top, the
way a chat app does. Two consequences we chose deliberately:

- **The owner list stays unpaginated, and is bounded instead.** Pinned-first over one `LIMIT` lets
  pins push every new thread off the page. Pagination would fix it and costs a cursor, a route
  contract and a rail that loads more; a cap costs one constant. `MAX_PINNED = 50` per user, and the
  query asks for `page_size + MAX_PINNED`, so a full set of pins still leaves a whole page of
  unpinned rows. The alternative is in ROADMAP if a user ever wants more than 50.
- **The cap is held by a per-user row lock, not by the thread's row.** The cap is an aggregate over
  the user's threads, so two pins of *different* threads lock different rows and both commit from 49.
  A conditional `UPDATE … WHERE (SELECT COUNT(*) …) < 50` does not close it either: MySQL forces the
  self-reference into a derived table, which materializes as a non-locking REPEATABLE READ snapshot.
  So `set_pinned` takes `SELECT id FROM user WHERE id = %s FOR UPDATE` first, then counts, then
  writes. Lock order (SCL-1): user row, then conversation row; no other path takes the user row, so
  there is no cycle with the posting path.
- **A pinned thread is exempt from the idle auto-archive pass.** A pin is the user saying to keep it.

---

## 2026-10-12 — Per-app rights for miniapps; execute needs every manifest grant (D-MINIAPP-3)

Plan: `~/.claude/plans/apps-tiles-permissions-1c26d9.md`. Owner, 2026-10-12 (S3–S9): "Aplikacja
powinna mieć uprawnienia: execute, edit, remove, view … per aplikacja." "Admin ma zawsze te wszystkie
uprawnienia i widzi wszystkie aplikacje." "Execute jest dynamicznie obliczane … jeżeli ma uprawnienia
do wykonania wszystkich akcji z manifestu miniapp to wtedy ma uprawnienie execute. Jeżeli nie to tylko
view." The owner vetoed O-2 of D-MINIAPP-2. This entry supersedes O-2, the `miniapps` /
`miniapps.approve` leaves (D-MINIAPP-2, D-ADMIN-ACL-2 O-C) and the per-view catalogue route.

- **One rule, in `miniapps/src/rights.py` and its JS twin `toolbox/launch-source.js`.** For user `u`
  with role `r`: `view` = admin, creator or member (a `miniapp_member` row for `u` or for `r`);
  `edit` / `remove` = admin, creator, or a member with `can_edit` / `can_remove`. `execute` in view `V`
  = `view` and an approval in `V`, and admin, or `artifact.launch` in `V` **and a tool grant for
  every action of the approved manifest** (S5). `test_execute_rule_agrees` runs the catalogue,
  `POST /launches` and the real toolbox checker over the same cases.
- **O-2 is replaced.** The checker reads the role's tool grants again. The manifest's full action set
  is stored at approve (`miniapp_activation.manifest_actions`); `allowed_actions` stays the call
  ceiling. Manifest `[A, B]`, approved `[A]`, grant `A` only → no execute. An approval made before
  the column existed (`NULL`) gives no execute to a non-admin (fail closed); the panel shows
  "Approve again". `RemoveMiniappTools` deleted the old `miniapp*` tool grants, so an operator must
  grant the manifest tools again.
- **Admin bypass (S4) is bounded.** Admin needs no grant and no membership, but a tool still runs only
  where `is_enabled` is `1` for the view, only within `allowed_actions`, and only for an approved
  version. `launches.create_launch` reads the role on the row it locks, so an admin demoted during
  the call gets no launch.
- **Creator = the panel user whose job ran `init`.** `versioned_artifact.created_job_id` (SQL 006)
  joins `job`, and only `requester_trust = 'account'` with `requester_key = 'user:<id>'` matches.
  Only the conversation service writes `account` trust, so a channel requester (email, Jira) never
  matches. This narrows the "never used for auth" note of `026_job_requester.sql` for this one join.
- **Rights rows hang off `versioned_artifact`** (`ON DELETE CASCADE`), so the one delete of
  D-MINIAPP-2 removes them. `init` treats a code that still has a row as taken (a wish moves to
  `-N`; an operator-named code gets `ARTIFACT_ALREADY_EXISTS`), so a left-over row of a half-done
  delete never hands its rights to a new artifact. A retry of the delete (by the same `remove`
  holder) finishes it.
- **Every route is `acl: "self"`.** The handler checks the per-app right: no `view` is `404` (no
  disclosure), `view` without the right is `403`. A launch without execute is now `403` (was `404`).
  Approve and preview also need admin or `artifact.launch` in the view (`404`). `can_remove` changes
  only for a caller who holds `remove`.
- **Writes**: `settings.py` (`update_settings`, `put_member`, `delete_member`), each with a
  `versioned_artifact_audit` row and no event (the data is miniapps-private). A member delete ends
  the app's live launches (all of them: per-user revoke is ROADMAP). A flag change keeps `view`, so
  it revokes nothing.
- **Schema notes.** MySQL refuses a `CHECK` on a column that has an FK action (error 3823), so "a user
  or a role, never both" is checked in `put_member`. `miniapps/acl.json` is deleted, and
  so is the unreleased migration `053_admin_leaves.sql` (it granted the removed `miniapps` leaf) with
  its `init` seed row. A development DB that ran it keeps a `miniapps` row that no registry holds; it
  grants nothing.

---

## 2026-10-12 — Module ACL resources in acl.json, an acl on every panel route (D-ADMIN-ACL-2)

Plan: `~/.claude/plans/module-acl-resources-fdefd3.md`. Owner, 2026-10-12: "naprawić wszystkie teraz,
nie później. Szczególnie ten ACL. Jak to jest w magento? Powinniśmy chyba wprowadzić plik acl.json i w
nim mieć te resource-y. Każdy route w panelu powinien być pokryty w ACL resource, inaczej powinien być
błąd automatycznie." Supersedes the leaf list of D-ADMIN-ACL-1, the "checked in the handler" parts of
D-MINIAPP-2 and the `acl_resources` key of D-E9-6.

- **`acl.json` holds the resources, not Python** (the Magento `etc/acl.xml`). The framework file
  `framework/access/acl.json` holds the core screens (`admin.*`) and `artifact.launch`; a module
  ships its own. `screens` are global panel leaves, `operations` are scoped grants. `access/acl.py`
  reads them into one registry (core first, then the enabled modules by name). An id is unique
  across all files. `ADMIN_SCREENS`, `ADMIN_RESOURCES` and `FRAMEWORK_OPERATIONS` are removed.
- **Every panel route names an `acl`** (the Magento controller `ADMIN_RESOURCE`). `Route.acl` has no
  default; a `di.json` route without `acl` fails `module:validate`, and any route with a missing or
  unknown `acl` stops `web` at start (`compose_routes`). Two values are not leaves (the Magento
  webapi `self` and `anonymous`): `self` lets every signed-in user in, and the handler scopes the
  rows (`can_reach`, `artifact.launch`, `conversation.*`); `anonymous` is only for an `auth: login`
  route (`POST /api/session`). No module handler checks a panel leaf; an AST test guards it.
- **A leaf of a disabled module leaves the registry** (role tree, `held_admin`, `grant:add`). Its
  `role_grant` rows stay and work again when the module is enabled. The registry has the lifetime of
  the route table: one per `web` start; a CLI command builds it on first use.
- **O-A:** `acl.json` `operations` replaces `di.json` `acl_resources`. A leftover key is a
  `module:validate` error.
- **O-B:** a module's ids start with the module name. `admin.artifacts*` is renamed
  `versioned_artifacts`, `versioned_artifacts.publish`, `versioned_artifacts.delete`, with no
  migration: the old ids were never shipped (only in local commit `d7118def`).
- **O-C:** a preview launch is its own route, `POST /api/miniapps/previews` (`acl:
  miniapps.approve`; *superseded by D-MINIAPP-3: `acl: self` and `edit` on the app*). A `preview` key on `POST /api/miniapps/launches` is `400`. A preview without
  the leaf is now `403` (it was `404`).
- **O-D:** a module route may name only its own leaves, core leaves, or the leaves of a module in its
  `sequence` (MOD-1).

---

## 2026-10-11 — Miniapp approval per artifact and view pins a version (D-MINIAPP-2)

Plan: `~/.claude/plans/artifacts-miniapps-panel-v2-a80bd2.md` (O-1, O-2, O-5, O-6, O-7). Owner reply,
2026-10-11: `/loop-skill implement plan …`, i.e. "implement the plan as recommended". That reply is
the CODE-5 waiver for each break below. **O-2 is a pending owner item**: it widens authority, and the
owner can veto it before merge (then the checker reads role tool grants again).

- **One approval per (artifact, agent_view)** (`miniapp_activation`, SQL 002). It pins
  `approved_version_id` **and** `approved_content_id` (the git tree id). A version id can repeat after
  an artifact is deleted and made again; the content id cannot, so a launch whose resolved content
  differs is `409` and the row is deleted. A launch serves the approved version, not `current`; a
  newer `current` shows `update_waiting` in the catalogue. Only `current` can be approved, with a
  compare-and-set on `expected_version_id`, under the retention lock (`va_ret:`), so prune cannot
  remove what is being pinned. SQL 002 drops the old per-version rows (O-7): each live app needs one
  approval after the upgrade.
- **O-2: the approval is the grant.** *Vetoed by the owner; replaced by D-MINIAPP-3 (every manifest
  action needs a role tool grant).* The `launch` checker reads no role tool grant: its tools are
  the approval's `allowed_actions` (∩ the ceiling ∩ `is_enabled`). It still requires
  `artifact.launch` in the view and the approval row for the launch's view and version.
- **`web` writes, the toolbox reads.** The approval is written by `web` (the trusted backend,
  D-BACKEND-1); the toolbox has `SELECT` only on `miniapp_activation`. Every store read goes through
  the toolbox `/admin` endpoint (`POST /admin/miniapps/<code>/resolve`).
- **One actor spelling: `service:web:user:<id>`.** The same string is the `/admin` capability
  subject, `activated_by` and the `versioned_artifact_audit` actor (`miniapp.approve`,
  `miniapp.revoke`). There is no event: `web` is the one writer.
- **Leaves, checked in the handler.** *Superseded 2026-10-12 by D-ADMIN-ACL-2: each route names its
  leaf in `di.json` `acl`, and preview is its own route.* `miniapps` (catalogue) and `miniapps.approve` (approve, revoke,
  preview). A module route in `di.json` cannot name a leaf, so `miniapps/src/routes.py` checks
  `accounts.may` (403). The scoped `artifact.launch` check answers 404.
- **Preview** launches `current` with no action; it needs `miniapps.approve` (*D-MINIAPP-3: `edit`
  on the app*).
- **Removed (CODE-5, waived):** the MCP tools `miniapp`, `miniapp_get_launch_spec`, `miniapp_list`
  (a data patch removes their switches and grants); the CLI `miniapp:activate/deactivate/list` and the
  miniapps Node CLI (O-5); `launch.manifest_fingerprint` is now always the no-manifest constant.
- **URL moves (O-6):** `POST /api/launches` → `POST /api/miniapps/launches`;
  `GET /api/agent-views/<id>/miniapps` → `GET /api/miniapps/agent-views/<id>/catalogue` (*D-MINIAPP-3:
  `GET /api/miniapps/apps`, one list over all views*). Launch
  actions, list, end and redeem stay framework routes.
- **Artifact admin is the panel's, through `/admin` (P2, P4).** `web` serves
  `/api/versioned_artifacts/artifacts` (list), `…/<code>/versions` (history, joined with the `ok`
  audit rows in one query), `…/<code>/publish` (make current, the toolbox CAS) and
  `DELETE …/<code>`, with the leaves `admin.artifacts`, `admin.artifacts.publish` and
  `admin.artifacts.delete`, checked in the handler (*superseded 2026-10-12 by D-ADMIN-ACL-2: renamed
  `versioned_artifacts*`, named in the route `acl`*). Every store read or write goes through the
  toolbox `/admin` endpoint as `service:web:user:<id>`.
- **One delete path, in this order** (plan §2.4), under the retention lock `va_ret:`: revoke the
  artifact's live launches (committed; a failure removes nothing), then the toolbox delete
  (`ARTIFACT_NOT_FOUND` counts as done, so a retry finishes a partial delete), then the
  `versioned_artifact` row (`web` deletes it; the toolbox lost its `DELETE` grant), then
  `artifact_delete_after`. The `miniapps` observer deletes the approval rows. That is hygiene, not
  the boundary: an approval pins a `content_id`, so it cannot approve a re-created artifact's bytes,
  and the dispatcher swallows an observer error.
- **`web` loads module observers.** `web` never runs `bootstrap()`, so `compose_routes` now also loads
  the `events.json` observers of the enabled modules (`load_module_observers`). Side effect: a panel
  `config_save_after` reaches the same observers as `config:set`.
- **O-3: only an agent creates an artifact.** `artifact:init`, `artifact:list`, `artifact:publish`,
  `artifact:delete`, the VA Node CLI and `_LOCAL_MODULE_COMMANDS` are removed (CODE-5, waived). The
  toolbox admin service cannot `init`.
- **O-4: no share password readback.** The encrypted copy (`auth_secret_enc`), `getAuth` and
  `artifact:auth --show` are removed; SQL 005 drops `auth_secret_enc` and the unused `owner` column
  (ownership is the store marker). A lost password is rotated. `artifact:auth` is a thin cron
  command: it calls `POST /admin/versioned-artifacts/<code>/auth` as `service:cli:<actor>` (no
  `docker exec`) and prints the password to the terminal only.

---

## 2026-10-11 — Admin panel screens are role resources (D-ADMIN-ACL-1)

Plan: `~/.claude/plans/admin-acl-leaves-175585.md`. Owner approval, 2026-10-11: "We should restrict
what users can see in admin panel in this new tree section "Admin" … each menu sidebar … Miniapps …
For entities like Users, Roles and others where we have CRUD, we should add each CRUD resource to the
tree as leaves", with the answers "1. ok [leaves are global] 2. ok [a user grants only leaves they
hold; only admin assigns admin] 3. dont build any safety guards not to delete admin user. we always
have cli and we can create users that way. 4. ok".

- **One leaf per admin screen, one per CRUD action** (`accounts.ADMIN_SCREENS`, 17 leaves, Miniapps
  included; *superseded 2026-10-12 by D-ADMIN-ACL-2: the leaves are in `acl.json` files*). A leaf is a `role_grant` row with `grant_kind = 'operation'` and **no scope**: admin
  screens list every view, so a leaf cannot be narrower than global. No new kind and no schema
  change: the scoped readers (`_SCOPE_MATCH`, the toolbox `GRANTS_SQL`) already treat a row with no
  scope as no grant. `_check_grant` keeps the two apart: a leaf takes no scope, any other name needs
  exactly one. Migration `053_admin_leaves` granted `miniapps` to every role that is not admin, so no
  one lost the screen (*removed unreleased 2026-10-12 with the leaf, D-MINIAPP-3*).
- **One check, on the route.** Each panel route names its leaf (`Route.acl`); `server._run` checks
  `accounts.may` before the handler. This replaces the 22 per-handler `_forbidden_unless` guards and
  the five coarse operations (`users.manage`, `grants.manage`, `config.write`, `admin.read`,
  `credentials.manage`). A test fails when an `/api/admin` route names no known leaf.
- **`admin` holds every leaf built in** (Magento's "All"); another role holds the leaves granted to it.
- **The writers keep their in-transaction actor check (RULES.md SEC-9).** The actor is
  `(id, role)`, the pair the route check authorized; the writer refuses when the locked row is
  inactive or its role changed. Inside the same transaction: only an `admin` actor creates, edits
  (role, active, password) or assigns an admin account (SEC-7); and an actor that is not admin adds
  or removes only the leaves its own role holds, read under the `agento.role_grant` lock. Accepted
  residual window: a leaf taken from the actor's role while its request is past the route check
  applies from the next request.
- **No last-admin guard** (owner, decision 3): the CLI (`user:create`, `user:set-role`) is the way
  back.
- Amends 2026-10-06 Roles are rows (that entry has the reversal bullet) and closes the ROADMAP.md
  item "custom admin-like roles".

---

## 2026-10-08 — AG-65 refresh outside the job

- **Problem.** The refresh lease belonged to the job, so one long or stuck job made a
  single-credential pool exclusive for its whole run (production: 9 of 10 workers idle for
  50 minutes). Waiting jobs slept out the renewed 300s TTL plus jitter even after release.
- **The consumer orchestrates the refresh, not the resolver.** `resolve()` still takes the
  lease in the selecting UPDATE, under the job's own owner. After the claim commits, the
  consumer calls the new `WorkspaceAdapter.refresh_credentials(credential, conn)`. The
  adapter runs its CLI once, headless, in a throwaway HOME with the stored expiry forced into
  the past, and persists a rotation. The lease owner stays the job's, so the existing renewal,
  owner-checked release and ABA guard need no second owner type.
- **Release only when the refresh made the credential fresh.** The consumer commits, re-reads
  the row, and drops the job if the row became ineligible (deleted, disabled, quarantined).
  It releases the lease only when `refresh_credentials` returned True and the re-read row is
  no longer `refresh_imminent`. Otherwise (False, an unexpected error, still near expiry) the
  job keeps the lease, as before AG-65. A refresh failure that the harness classifies reuses
  the existing handlers: auth → poison, transient auth / usage limit → throttle.
- **Timing contract: 60 < 120 < 300.** The refresh subprocess times out at 60s, the claim
  lease TTL is 120s, and the renewed lease TTL stays 300s. A guard test pins the order, so a
  hung refresh can never outlive its lease.
- **Wake on release.** A release that freed a row sets `scheduled_after = NOW()` on TODO jobs
  whose `error_class = 'CredentialsBusyError'`. It is cross-scope on purpose: the job row has
  no scope column, and a woken job of another scope only re-runs `resolve()` and defers
  again. Residual race: a waiter whose deferral commits after the wake waits at most 120s +
  jitter.
- **A separate persist gate.** The refresh path persists when the access or refresh token
  changed, or the expiry differs from the marker. The post-run capture keeps its "refresh
  token changed" gate, so the `rotated WITHOUT holding a refresh lease` ERROR now means "a job
  outlived a token lifetime".
- **Startup refresh, probed on Claude Code 2.1.291 and Codex 0.157.0 (fake tokens).** Claude
  refreshes at startup when `expiresAt` is past. Codex refreshes at startup only when the
  access-token JWT `exp` is past; an old `last_refresh` alone makes it refresh only after a 401.
  So for a JWT the Codex adapter puts `exp` into the past in the throw-away `auth.json` (header
  and signature kept; the CLI does not check the signature) and never persists that edited
  token. An opaque token still uses the `last_refresh` marker. If a CLI does not refresh,
  `refresh_credentials` returns False and the job keeps the lease: the old behaviour.
- **A refused refresh token is transient, not poison.** Claude 2.1.291 says "OAuth session
  expired and could not be refreshed" and empties its `.credentials.json` (the empty-token gate
  stops that from being persisted). Codex says "access token could not be refreshed" /
  "Failed to refresh token status=401" on stderr. Both classify as `TransientAuthError`, so
  `_handle_transient_auth` applies (2026-08-04: a replayed spent token is transient).
- **Capabilities are minted after the refresh.** The refresh can take up to 60s, and the REST
  capability lives only 120s (AG-16).
- **Live e2e:** `tests/e2e/test_refresh_real_cli.py` moves a real credential's expiry into the
  horizon and asserts the rotation is persisted and the lease freed. It rotates a real
  single-use refresh token.
- **On the runner split (rebase, 2026-10-15).** `cron` starts no CLI, so `refresh_credentials`
  runs its CLI through `runner.client.run`, with the throw-away HOME under `/workspace/.tmp`
  (`client.shared_tmp()`). The runner gives the HOME back to `agent` before its terminal frame,
  so the rotation is read and persisted in `cron`, as before. The env scrub is gone: the runner
  holds no store. The client adds 30s of transport slack, so 60 + 30 < 120 still holds.
## 2026-10-10 — The consumer's transitions run at READ COMMITTED

`Consumer._db()` borrows with `isolation="READ COMMITTED"`, and `db.pooled` holds that level as a
SESSION setting for the whole checkout, restoring the global default at return. The finalizer hook
(§5.3) runs inside those transactions, in EVERY transition that ends an attempt — success, failure,
abandon, retry, recovery — and under the server default a transition is wrong in two ways at once:

- **Stale reads.** The transaction's FIRST read fixes a snapshot, and taking a row lock afterwards
  does not refresh it. A finalizer that waits on a lock then reads cannot see what the session it
  waited for committed. (A write is unaffected: an `UPDATE`/`DELETE` performs a *current* read. That
  is why the finalizer's two cleanups are ranged statements and not a plain `SELECT` of ids followed
  by a write by id — the select-then-write shape reads the stale snapshot and silently misses rows.
  `test_a_partial_committed_before_the_lock_but_after_the_snapshot_is_dropped` and
  `test_a_reply_attached_before_the_job_lock_but_after_the_snapshot_reaches_terminal` both fail if
  either statement is converted back to it.)
- **Gap locks.** A ranged `UPDATE`/`DELETE` on a *secondary* index takes next-key (gap) locks, and a
  neighbouring run inserting its own `conversation_event` or `message` row lands inside a gap. At
  100–200 parallel runs that is a deadlock, not a wait: `test_orchestration_scale` produced 52 MySQL
  1213s with these two writes at REPEATABLE READ, and 0 at READ COMMITTED (SCL-1).

READ COMMITTED answers both — every statement reads the latest committed version, and InnoDB takes
record locks without gaps.

- **At the consumer, not in the module.** It is a framework guarantee the hook contract states, so
  every module's finalizer gets it. Set per call site instead, the hardest-to-test paths (recovery,
  retry) would have kept the default.
- **Nothing there needs a repeatable range read.** Every read in a transition is a point lookup
  guarded by a row lock, where fresher is strictly better.
- **The pool owns the setting, for the whole checkout.** `db.pooled` grew an `isolation=`
  parameter: it applies the level in the same guarded region as the checkout ping (so a pooled
  connection too dead to take it is discarded and replaced rather than failing the borrow) and
  restores `@@GLOBAL.transaction_isolation` at return. `SET TRANSACTION` *without* `SESSION` was
  tried first and is wrong here: it binds only the NEXT transaction, so a checkout that commits
  twice — credential selection commits before the capability check, which can reach the abandon
  finalizer — silently finishes at the server default. The pool undoing a session setting is what
  keeps TST-2's "nothing outlives the checkout" rule true, rather than prohibiting it.
- **One funnel, asserted.** Stale-job recovery used to open its own connection; it borrows now.
  `test_the_consumer_borrows_every_connection_at_read_committed` walks `consumer.py`'s AST and
  fails if any method but `_maybe_reload_bootstrap` (which never reaches a finalizer) opens one
  directly.

---

## 2026-10-10 — The conversation delta sink runs at READ COMMITTED

The finalizer deletes an attempt's `assistant.partial` / `reasoning.partial` events, and
`execution_deltas.close()` only QUEUES the tail — so a partial can reach the sink after that
cleanup committed. The sink therefore refuses a live-text fragment whose `execution` is no longer
`running`, and reads that status after the batch has taken its threads' row locks: the finalizer
takes the same lock before it deletes, so it either committed before the read or waits for the
batch.

- **`SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED` on the sink's own connection.** Under
  the server default (REPEATABLE READ) every plain SELECT answers from the snapshot the
  transaction's FIRST read took — here the cap lookups, before any lock — and taking a row lock
  does NOT refresh it. The status check would read `running` from before the finalization and let
  the partial through.
- **Not a locking read.** `SELECT … FOR SHARE` would also read the latest committed row, but it
  takes `execution` AFTER the thread lock, while the finalizer takes `execution` BEFORE it — two
  transactions on the same two rows in opposite orders, which is a deadlock bought for nothing.
- **Connection-local.** It is set in `ConversationDeltaSink._connection()` and binds that one
  connection. The consumer's transitions reach the same level by their own route (above); no
  session is changed from outside itself. The sink needs no repeatable range read: every
  budget is seeded per execution and every write is an `INSERT IGNORE`.
- **Guarded by a test.** `test_a_finalization_between_the_batchs_first_read_and_its_lock_is_seen`
  finalizes from a second connection inside an open batch. Reverting the isolation line makes it
  fail.

---

## 2026-10-10 — The backend is trusted; no keyholder service (D-BACKEND-2)

Owner, 2026-10-10: "i dont get why backend is untrusted. i want it to be trusted and we need to
change maybe CLAUDE.md or RULES.md to make it happen. so skip this point, write decision, change
project principles and go on with the rest of followups." Plan: `pr61-review-comments-b284ea`
(WI-1), PR #61 review comment C3.

- **D-BACKEND-2: the trust boundary is the runner, not the backend.** `cron` and `web` are one
  trusted backend (D-BACKEND-1). They hold the key, by design:
  - `AGENTO_ENCRYPTION_KEY` (the shared `env_file`, `secrets.env`) and the `agento_backend` DB
    user;
  - they decrypt `credential` rows (select, lease, capture, re-login, limits, the model tester);
  - `bootstrap()` decrypts DEFAULT-scope `obscure` config, and module observers in `cron` use
    what they need (the `jira` token check, the `app_monitor` SMTP password).
  zero-trust.md marks each of these rows `Part of the model (D-BACKEND-2)`.
- **The strict keyholder path is dropped, not deferred.** PRD §31.12–15 and §32 D/E (move select,
  lease, decrypt and capture to the toolbox or a keyholder service, so no browser-facing process
  holds the key) are not planned. The ROADMAP bullet is deleted.
- **What stays.** Tool secrets live in the toolbox, because the agent reaches the toolbox and
  never the backend. `"access": "toolbox_only"` and `"allowEnv": false` stay: they keep a field
  away from Python where a channel needs that. A change passes no tool credential to a runner or an
  agent, and no decrypted secret to the browser (D-PANEL-ADMIN-1, RULES.md SEC-1).
- **The panel runs `local` testers.** With the backend trusted, there is no reason to keep module
  code out of `web`. `web` runs a `local` tester in its own process, as `config:test` does in
  `cron`, and registers the harnesses of the enabled modules again when `modules.json` changes
  (`harness_reloader()`). Chosen over a web→cron request table: no new table, poller or frontend
  polling. To reach a runner, `web` mounts every `runner-<i>-sock` read-only, like `cron`.
- **Amends:** RULES.md goal 1 and SEC-1 (owner, 2026-10-10); O1's "the strict path is a ROADMAP
  follow-up"; D-BACKEND-1's "`local` testers and replay stay in the TUI"; D-PANEL-ADMIN-1's
  "a `local` tester would load module code into `web`"; the 2026-10-07 model tester's "CLI and TUI
  only"; the Network split's "only cron and runner-<i> mount it". Each keeps its text and has an
  appended amended line (DOC-2).

## 2026-10-10 — The admin TUI is deprecated

saipix, PR #61 review, 2026-10-10 (comment C2): "We should mark whole TUI code as obsolete. We will
keep it in v1.0.0 for backward compatibility but users should migrate to admin panel. We will still
keep cli commands longterm." Plan: `pr61-review-comments-b284ea` (WI-3).

- **Deprecated, not removed.** `agento admin` writes one line to stderr when it starts, and its
  help text says "(deprecated)". The TUI stays in v1.0.0 and is removed after it (ROADMAP.md
  "Deprecation removals").
- **The panel is the path; the CLI stays long term.** Each action that the panel does not do has a
  CLI command ([docs/cli/admin.md](docs/cli/admin.md)). Docs give the panel or CLI path first.
- **No new TUI work.** The "TUI module titles" follow-up is deleted from ROADMAP.md.
- **`framework/admin/data.py` stays** after the removal: `web` uses it (`web/admin_api.py`,
  `web/api.py`).
- This amends the 2026-10-02 entry ("the TUI stays the fallback").

## 2026-10-10 — `job.session_id` is the one session store

Owner, 2026-10-10, in the plan session: "job.session_id is the one store (Recommended)". Plan:
`pr61-review-comments-b284ea` (WI-8), PR #61 review comment C3.

- **One store.** Resume and pause read and write `job.session_id`. The unused column
  `execution.harness_session_id` (declared, never read or written) is dropped by the conversation
  module's migration `005_drop_harness_session_id.sql`.
- **Why `job` and not `execution`:** `job` is a framework table, so resume works with the
  conversation module off (MOD-2). `execution` is module-owned.
- The ROADMAP follow-up named the other direction ("make `execution.harness_session_id` the only
  place"); this entry replaces it.

## 2026-10-10 — Per-run uid in the runner

Plan: `pr61-review-comments-b284ea` (WI-9), PR #61 review comment C3. It closes the zero-trust.md
co-tenant row: concurrent runs in one runner shared the `agent` uid, so one run could read another
run's live capability off disk. O7 (one long-lived runner pool, not a container per run) stands.

- **A root server that runs no harness code.** The runner server runs as root with
  `cap_drop: [ALL]` and only `SETUID`, `SETGID`, `CHOWN`, `FOWNER`, `FSETID`, `DAC_READ_SEARCH`,
  `KILL`; `no-new-privileges:true` stays. It allocates a uid, prepares the run dir, spawns a
  process as that uid, relays bytes and cleans up. It no longer calls `bootstrap()` or the harness
  registry.
- **One unprivileged worker per run.** `python -m agento.framework.runner.worker` runs as the run
  uid (primary gid = uid, no other group). It reads the request, with the run's secrets, on stdin
  (never argv or a file, O8), calls `harness_reloader()` and the harness `Runner`, and writes the
  `wire` NDJSON events to stdout. So the `Runner` protocol stays open: an HTTP runner runs in the
  worker like a subprocess runner. `_run` and `_pty` drop to the run uid too.
- **A fixed uid range per runner.** `RUN_UID_BASE = 20000`, `RUN_UID_SLOTS = 256`; runner `i` owns
  `RUN_UID_BASE + (i-1) * RUN_UID_SLOTS` and the next 255. A server with `AGENTO_RUNNER_MAX_PROCS`
  above `RUN_UID_SLOTS` does not start, so two runners never overlap. These are module constants,
  not env knobs: a knob comes when an operator asks.
- **The run dir is shared by group with the toolbox.** The toolbox writes into a live run dir
  (desks, Jira attachments). The server accepts a HOME only under `/workspace/artifacts/` or
  `/workspace/.tmp/`, opened one component at a time with no symlink, and walks it on descriptors
  to `uid:uid`. A file with another hard link keeps its owner on the way in (its inode can be outside the dir); on the way back one that the retiring run's uid or gid holds is changed too. Dirs get `2770`; files keep their mode, because a CLI checks some of them (ssh
  refuses a group-writable `~/.ssh/config`) and the toolbox writes only files it creates
  (`0660`). The run umask is `002`. The toolbox drops to `agent` with every run gid as a
  supplementary group (`setpriv --groups`, not `gosu`). Another run is "other" and gets nothing.
- **Cleanup before the terminal frame.** After exit (also after a kill) the server kills every
  process of the uid (`kill(-1)` from a child with that uid, so a `setsid` descendant dies too),
  gives the dir back to `agent:agent`, frees the uid, and only then sends the held `result` /
  `error` / `done`. So credential capture starts only when the HOME is `agent`'s again.
- **`signal`** reaches every process of the run uid the same way.

---

## 2026-10-07 — A Tools/Skills draft is bound to its scope, held per scope

The Tools and Skills screens moved from a write per checkbox to the Roles pattern: a draft, then one
batch of `PUT /api/admin/config` on Save. Their scope lives in the URL (`ScopePicker`), and the
screen stays mounted across a change of it, so the draft outlives the scope it was made in while
`useConfigWrite` resolves the scope **at render** — an unbound draft saved after a scope change would
write scope A's edits into scope B.

- **Drafts are a map keyed by the scope query**, not one slot. The key does the binding, so no write
  can cross scopes, and editing scope B cannot destroy scope A's unsaved work.
- **Bound, not discarded.** Leaving a scope hides its draft, returning shows it again, and the drafts
  die with the page like any other unsaved form. A confirm dialog before a scope change (what the
  Roles page has, because it owns its scope `Select`) would therefore guard nothing.
- **The draft clears in `onSuccess`, not `onSettled`**, and only after that screen's own list query
  has refetched: a partly failed batch rejects, and the draft is the only retry path.

The write carries its scope too. `useConfigWrite` reads the scope from the URL at render, and React
Query runs a mutation from the latest render — so a scope change between the click and the request
would send the batch to the scope now on screen. `mutate(writes)` binds `scope`/`scope_id` into the
mutation variables at the call, so the writes land where the draft was made. The draft is also kept
when the refresh after a save fails: the screen cannot show what is stored, so the draft stays as the
only record of the intent.

---

## 2026-10-06 — Claude Code 2.1.291 upgrade: what Agento reads and writes

Owner: the repo owner approved the scope in the AG-27 session on 2026-10-06 ("zaimplementuj
zaproponowane poprawki 1-5"); the design choices below are the implementer's, reviewed in the loop.

- **Claude multi-result stream.** A background subagent makes the CLI print one `result` event
  per turn (`result_index` 0, 1, …). Captured on 2.1.291: two results, 2 + 1 turns, 18 + 10 input
  tokens, 3528 + 2145 ms, and the same `total_cost_usd` (0.0560496) in both. So turns, tokens and
  duration are per result and are summed; the cost is cumulative and is the `max`, which stays
  right if a later CLI makes it per turn and cumulative. Any `is_error` result fails the run.
- **Claude trust pre-accept.** The interactive TUI asks "trust this folder" once per cwd, default
  "No, exit". Agento writes `projects["<run dir>"].hasTrustDialogAccepted = true` into the run's
  own `.claude.json` and nothing else: not the developer's captured `projects` map (its
  `enabledMcpjsonServers: []` turns the toolbox off), not a parent path, and not
  `CLAUDE_CODE_SANDBOXED`, which turns off more gates than this one dialog. The run dir is HOME
  and cwd and has the same path in cron and the sandbox, so the key matches. The same file also
  gets `hasCompletedOnboarding = true` (the first-run theme picker): a credential logged in
  through the runner does not carry it, so it is run state, not credential identity (2026-10-26).
- **`claude/personality` removed.** It was written to `.claude.json` `systemPrompt`, which the CLI
  does not read: with the key set, 2/2 replies ignored it; the same text through
  `--append-system-prompt` was followed. It is not a declared `system.json` field. `SOUL.md` is
  the personality mechanism. No alias (CODE-5: an old form that never worked needs none).
- **`claude/trust_level = full`** now writes `permissions.defaultMode = "bypassPermissions"`; the
  old `permissions.dangerouslySkipPermissions` is not a settings key (headless init reported
  `permissionMode: default` with it, `bypassPermissions` with `defaultMode`).

---

---

---

---

---

---

---

---

---

## 2026-10-09 — Runtime split: owner decisions O1–O12

Plan: `refactor-runtime-split` (all or nothing, one gate). Owner approval S4, 2026-10-09 (quoted
in D-BACKEND-1): each open item takes the plan's recommendation. This entry is the index. The
entries below give the detail where one exists.

| ID | Decision | Where |
|---|---|---|
| O1 | Credential path = MVC with one trusted backend. `cron` selects, leases, decrypts and captures credentials; `web` and `cron` share the key and one DB user. The strict path (the toolbox holds the credentials) is a ROADMAP follow-up. *Amended 2026-10-10 by D-BACKEND-2.* | D-BACKEND-1 |
| O2 | No process retry inside one attempt. The durable retry with resume stays the only retry. *Done 2026-10-10 (cheap form, PR #61).* | struck; ROADMAP follow-up |
| O3 | No `AUTH_REQUIRED` wait state. An exhausted credential pool still ends the job `DEAD`. *Done 2026-10-10 (cheap form, PR #61).* | struck; ROADMAP follow-up |
| O4 | `app/code` in `cron` is trusted operator code. | same-uid stack entry |
| O5 | `TranscriptReader` leaves the harness contract (5 → 4 members). | below |
| O6 | The execution model stays module-owned. | below |
| O7 | One long-lived runner pool, not a container per run. | runner entry |
| O8 | Run secrets cross the runner socket in memory (extends D-SSH-1). | runner entry; zero-trust.md |
| O9 | FastAPI with dataclasses; Pydantic only as an install dependency. | FastAPI entry |
| O10 | Three DB users; MySQL on host loopback. | below; network entry |
| O11 | The v0.16 shims are removed; the pre-0.15 fallback waits for a prod check. | below |
| O12 | MySQL `max_connections` 600; `AGENTO_CONSUMER_MAX_WORKERS` default stays 10. | below; pool entry |

- **O5.** `job.toolbox_mcp_calls` is the number of calls the toolbox dispatcher audited
  (`tool_invocation`) on the attempt's `mcp_job` capability: the newest such row of the job,
  because each attempt mints one and the attempts of a job run one after another. It does not
  key on `execution`, because `execution_id` is NULL when the conversation module is off. No
  agent_view → `NULL` (no capability). No transcript is parsed, so a vendor format change cannot
  break the count. `TranscriptReader`, `ToolUse` and `ParseSummary` stay importable until v0.18
  (CODE-5, ROADMAP.md).
- **O6.** The conversation module keeps `execution`, `execution_delta` and `job_event_outbox`
  (MOD-2). Runner events map onto the existing seams (fragment → delta, session →
  `_save_session_id`, pid → `_save_pid`, result → finalize). The one new column is
  `job.runner_ref` (`051_job_runner_ref`), which liveness needs. It is not an execution model.
- **O10.** `cron_agent` is the migration user; only `setup:upgrade` connects as it.
  `agento_backend` (`cron`, `web`) gets DML on every table. `agento_toolbox` gets only the
  tables and rights its SQL uses (`framework/db_grants.py`, deny by default, pinned by a test);
  it has no grant on `credential`. `setup:upgrade` makes the grants again on each run, so a new
  module table gets its grants on the next upgrade. `agento upgrade` runs the one-time root
  grant. MySQL publishes its port on `127.0.0.1` only; the override file can open it again.
  See [docs/cli/upgrade.md](docs/cli/upgrade.md#database-users).
- **O11.** The shims due in v0.16 are removed (CHANGELOG.md). The pre-0.15
  `agent_view/provider` fallback stays until a read-only prod check shows the data patch ran
  everywhere. The `credential.agent_type` column drop needs a migration and stays open.
- **O12.** A 200-job burst opens more connections than the MySQL default of 151 allows, so
  compose and CI set 600. 200 workers is an operator setting; the default stays 10. Size
  `max_workers` against `max_connections` ([publisher-consumer.md](docs/architecture/publisher-consumer.md)).

## 2026-10-09 — Network split: db-net, exec-net, web-net

Plan: `refactor-runtime-split` WS7 (§31.3; owner approval S4, O10). It replaces the flat
`agento-net`.

- **Three networks, each for one reason.** `db-net` (mysql, cron, web, toolbox): the services
  that hold a DB user. `exec-net` (runner-<i>, sandbox, toolbox, proxy): where agents run; they
  reach the toolbox, and the panel origin on `proxy` (they get its URL, E8). `web-net` (proxy,
  web): the proxy reaches `web`. `artifacts` keeps no `networks:` key. The reachability table is
  in docs/architecture/containers.md#network, and `docker/smoke/runner-net-smoke.sh` checks
  each cell. The security claims are the "no" cells: no agent container reaches `mysql`, `web`
  or `cron`, and `cron` does not reach `proxy`.
  *Amended 2026-10-10: the idle `sandbox` service is retired; `agento run` and `doctor` exec into
  `runner-1`. The sandbox image stays.*
- **No network is `internal`.** Agents and vendor CLIs need egress, and `cron` calls vendor APIs
  (credential refresh, limits).
- **The Docker Desktop gap.** Desktop forwards `host.docker.internal` (also its raw IP) to host
  loopback, where MySQL is published (`127.0.0.1:${MYSQL_PORT}`). Measured (WS7 spike A2): from
  the runner, a TCP connect to MySQL works there, and `extra_hosts` hides only the name. No
  compose setting closes it while egress stays open. So on Desktop the guard is MySQL
  authentication: the runner and sandbox hold no DB user (WS5, WS8). On Linux the route fails;
  the smoke checks it there and skips it on Desktop. zero-trust.md lists it as debt; it is not
  an accepted exception until the owner says so.
- **No `pid:` key on any service.** The runner's peer check (SO_PEERCRED pid 0 = a peer from
  another PID namespace) trusts every container that mounts `runner-<i>-sock`, so only cron
  and runner-<i> mount it (another runner's agent is pid 0 too); `pid: host` or
  `pid: service:runner-<i>` would break it.
  *Amended 2026-10-10 by D-BACKEND-2:* `web` mounts every socket read-only too (panel `local`
  testers); it is a trusted backend process like `cron`.
- **The override file breaks loudly (CODE-5).** A user `docker-compose.override.yml` that names
  `agento-net` fails at `docker compose up` with an undefined-network error. We keep no
  `agento-net` alias: an empty alias network would let such an override start, with its service
  cut off from every container and no error. docs/deployment/docker-compose-override.md has the
  upgrade note.
- **Fresh MySQL needs both grant rows for the migration user.** The mysql image grants
  `cron_agent` on the exact name `` `cron\_agent` ``. A table GRANT is checked against that row,
  so `001_migrate_user.sql` adds GRANT OPTION there too (without it, setup:upgrade fails with
  MySQL 1142 on a fresh install). The database-level GRANT in `db_grants.py` is a `_` pattern
  and needs the pattern row (without it, 1044). Found when the WS7 smoke started a fresh stack.

## 2026-10-09 — `web` and `cron` are one trusted backend (D-BACKEND-1)

Owner, 2026-10-09 (S4): "can't we just have 1 python backend for admin and cron? Runner would
be separated as we planned." and then "yes, and start /loop /loop-skill for implementation".
Plan: `refactor-runtime-split` WS11 (O1 = MVC).

- **D-BACKEND-1: one backend, two processes.** `web` (the panel API) and `cron` (the worker)
  use one image, the same `env_file` (with `AGENTO_ENCRYPTION_KEY`) and one DB user
  (`agento_backend`). They stay two compose services, so a 200-job burst does not starve the
  panel on the GIL and a consumer restart does not cut SSE streams. The hard boundary is the
  runner (entry below): it holds no key and no DB. `test_provisioning.py` pins the shared env file;
  `runner/test_runner_boundary.py` pins the runner's empty one.
- **The cost, said plainly:** a compromise of the browser-facing `web` process now exposes the
  key and so the plaintext credentials (before: only encrypted rows). This supersedes
  D-PANEL-LOGIN-1 and the "web holds no key" reason in D-PANEL-ADMIN-1. It amends PRD §4,
  §17/§19, §31.12–15 and §32 D (not met).
- **Panel re-login without RSA.** `web` encrypts the pasted code with `crypto.encrypt` (the
  key), and the worker decrypts it with `crypto.decrypt`. Both sides call `crypto.py`, not
  `get_encryptor()`, because `web` never runs `bootstrap()` and so never sees a registered
  backend. The per-login RSA key pair is deleted. `credential_login.code_key` stays in the
  schema, unused and NULL (a nullable column needs no migration).
- **The service names stay `cron` and `web`.** The plan named them `backend-worker` and
  `backend-api`. A rename breaks every user-owned `docker-compose.override.yml` keyed `cron:`
  or `web:` (Compose then makes a new service with no image), every container name in
  runbooks (`<project>-cron-1`) and about 125 doc lines, for no security gain. The env file and
  the DB user are what make one backend.
- **Not changed:** no new panel feature that the key would allow. D-PANEL-ADMIN-1 stands: no
  secret value goes to or from the browser; secret writes, `local` testers and replay stay
  in the TUI.
  *Amended 2026-10-10 by D-BACKEND-2: the panel runs `local` testers; the TUI is deprecated.*

## 2026-10-09 — The same-uid hardening stack leaves `cron`; `app/code` there is trusted (O4)

Plan: `refactor-runtime-split` WS6 (O4, owner S4). It needs the runner entry below: no agent
runs in `cron` any more (`runner/test_spawn_guard.py`).

- **Removed:** `docker/cron/drop.py`, `docker/cron/split-env.py`, `framework/store_env.py`,
  `framework/credential_store_env.py`, the `--store` branch of `launch.sh`, and
  `make_non_dumpable()` in the framework CLI. The store values go back to `os.environ`.
- **Kept:** the env whitelist (CFG-2), now one root-only file `/opt/cron-agent/env` that
  `launch.sh` imports before `setpriv`; the cron SSH guard (the runner starts through the same
  entrypoint); `process_hardening.py` (the runner server calls it). The store-name strip in
  `harness_base_env()` is removed too: `cron` starts no CLI, and the runner has no store.
- **O4.** `app/code` cron jobs, observers and data patches run in `cron` with the database
  credentials and the key. They are operator-installed code and are trusted. zero-trust.md has
  the row.
- **SEC-9.** Each removed guard, its invariant and where it lives now:
  [zero-trust.md](docs/architecture/zero-trust.md#what-the-runner-split-replaced).
- This supersedes the V0 delivery in D-SSH-1 residual channel (6) and channel (4)'s
  "every framework CLI is non-dumpable": the peer those closed against is now in another
  container.

---

## 2026-10-09 — Agent CLIs run in a runner service, over a Unix socket

Plan: `refactor-runtime-split` WS5 (O7, O8). Details: [docs/architecture/runner.md](docs/architecture/runner.md).

- **A long-lived runner, not a container per run.** A container per run costs 0.5–1 s and
  needs `docker.sock`. One `runner-<i>` service per `AGENTO_RUNNER_COUNT`, each with a fixed
  socket name, so the owner of a run is a name plus a boot id (`job.runner_ref`).
- **Socket activation.** A root script binds the socket in a root 0755 directory and starts
  the server as `agent` with the listener on fd 3. An agent cannot replace the socket, so a
  boot id on that name can only change with a container start.
  *Amended 2026-10-10 by Per-run uid in the runner: the server runs as root and starts each run
  as its own uid.*
- **`unknown` is never `dead`.** An owner that does not answer blocks recovery and resume; no
  timeout changes that. A wrong `dead` runs one session twice; a wrong `unknown` only waits.
- **`signal` carries the boot id to the server.** The server sends a signal only for its own
  boot, so an old ref cannot reach a new run with the same tag.
- **The runner has no database (`db.DISABLED`).** `get_connection` fails at once, so a module
  observer in `bootstrap(db_conn=None)` cannot hang on a host it cannot reach. Smaller than a
  change to every `module_ready` observer.
- **Usage is a `usage` event.** `SubprocessRunner._record_usage` opened a connection; the
  runner now sends the numbers and the worker writes the row.
- **The delta seam is split.** The runner maps lines with the harness's mapper; the worker
  keeps seq, redaction and the sink, because only it holds the run's secrets and the
  database.
- **Error names survive the socket.** The retry policy reads the class name, so every name it
  lists (`ValueError`, `KeyError`, …) keeps its class.
- **SIGTERM exits at once, no drain.** The runs die with the PID namespace; the worker gets
  "runner connection lost" with the session id, and the durable retry resumes it.
- **Temporary HOMEs go under `/workspace/.tmp`.** The runner sees `/workspace` at the same
  path; `TMPDIR` in each container does not.
- **One runner entrypoint branch, not a copy of the sandbox entrypoint.** The cron image's
  `/entrypoint.sh` is cron's; `runner` as the first argument runs the same SSH guard, then
  `listen.py`. A copy of the sandbox entrypoint would end in `gosu agent`, and `listen.py`
  must bind as root.
- **The operator TTY login runs the panel's login.** `credential:register` calls the
  harness's `start_web_login` (a CLI on a PTY in a runner) and reads the code from the
  operator's terminal (`attended_login`). No byte relay of a full-screen CLI: the runner PTY is
  `TERM=dumb`, sized for one-line URLs.

---

## 2026-10-09 — The consumer pools its DB connections with a stdlib queue

Plan: `refactor-runtime-split` WS1 (SCL-1). Benchmark at 100 jobs
(`tests/integration/test_orchestration_scale.py`): 13 → 1.1 connections per job.

- **Stdlib, not a pool library.** `db.pooled(config)` keeps one `queue.Queue` of idle
  connections per config, capped at `max_workers`. It is ~40 lines; a library adds a dependency
  (SEC-11) for the same thing.
- **Checkout never blocks.** With nothing idle it opens a new connection. A claim holds a row
  lock in its transaction while `job_claim_before` observers borrow a second connection, so a
  blocking pool of N could deadlock at N claims. The idle cap bounds what is kept, not what is
  open; MySQL `max_connections` (600 in compose) bounds the rest.
- **Clean at return.** A ping at checkout, a rollback at return, and a connection that raised is
  closed, never pooled.
- **No session state.** `GET_LOCK` and `SET SESSION` outlive a checkout, so the next borrower
  would get the lock or the setting. A file that runs either never uses `pooled` (a test guards
  this).
- **The build freshness check is remembered for one poll interval per agent_view.** At base it
  was ~40% of claim → spawn. A config change reaches new runs within one poll interval, the same
  delay as hot-reload. A failed check is not remembered.

---

## 2026-10-09 — `web` runs on FastAPI and uvicorn; Pydantic only as an install dependency

Plan: `refactor-runtime-split` WS9 (O9). Owner, 2026-10-08: "We dont need Pydentic, we can use
dataclasses as it sufice."

- **What changed.** `web/server.py` was `ThreadingHTTPServer`. It is now a FastAPI app under
  uvicorn. Handlers stay `api.Request` -> `api.Response` dataclasses and run in the thread pool.
  There is no OpenAPI surface (`docs_url`, `redoc_url`, `openapi_url` are `None`).
- **The CODE-1 / SEC-11 exception.** FastAPI's install metadata requires `pydantic` and
  `pydantic-core`, so both are in `uv.lock` and in the cron image (also used by `web`). Our code
  never imports them: `test_architecture_boundaries.py::test_no_pydantic_import` (TST-2). The
  2026-10-08 entry below still holds. Starlette alone has no Pydantic, if zero Pydantic is wanted.
- **SEC-12 stays in one place.** One pure ASGI middleware (`Sec12`) runs the old order: private
  limiter -> identity -> stranger refusal -> route. Every 401/403 is counted, and fails closed to
  503. Routes are read from the live `api.ROUTES` table per request, by the raw (not decoded) path,
  so the di.json regex contract does not change (CODE-5).
- **Streams stay sync generators.** The plan said "async generator". The 34 MySQL tests of
  `conversation/src/stream.py` drive it with `next()` and a fake clock. So the listener calls
  `next()` on its own thread budget (`MAX_STREAMS`, 256) instead, and a stream never holds a
  request-pool thread. The cost is one thread per open stream, as before. Revisit with an async
  poll loop when that ceiling is reached.
- **uvicorn flags.** `access_log=False` (the query can carry `cap` or an exchange code, SEC-6;
  `Sec12` logs `METHOD path status`), `server_header=False`, `proxy_headers=False` (no hop is
  trusted for the client address).

---

## 2026-10-08 — Keep dataclasses; no Pydantic

Owner, 2026-10-08: "yes, add this Pydentic decision to DECISION.md today". Re-checks
2026-02-19 Python port now that the panel API (`src/agento/web/`) takes untrusted JSON.

- **Measured, not guessed.** Every hand-written parse site was read (request bodies, `from_row`,
  module config `from_dict`, `harness/descriptor.py` `from_declaration`, the shape part of
  `module_validator.py`). About 730 lines would become about 480 with Pydantic v2: net about -250
  of about 49.7k Python lines in `src` (0.5%). Estimates, ±25% per area; the sign per area is firm.
- **The trust boundary gets longer, not shorter.** Panel API body checks are 1–3 lines each today
  (~65 lines). Pydantic needs ~12 small models plus a `ValidationError`→400 adapter (~95 lines).
  Lax mode also accepts `"5"` as an int and `1` as a bool, which the hand checks reject, so it would
  need strict mode.
- **The saving is on trusted input** (DB rows, manifests checked at setup), where the hand code
  causes no defects. About 1190 of the 1346 lines of `module_validator.py` are cross-module and
  security rules that no schema library removes.
- **Costs.** `pydantic-core` is one more native (Rust) wheel in the locked set and the host CLI;
  validation on `Job.from_row` adds cost in the consumer claim path (SCL-1); error messages change
  unless each one becomes a custom error. There is no `to_dict` today, so `model_dump` saves nothing.
- **Revisit when** the panel API grows well past today's ~65 lines of body checks. Then the scope is
  Pydantic at the HTTP boundary only, in strict mode, with a new entry here.

---

## 2026-10-07 — A model id is checked by the harness itself, not against a list we keep

Plan: `~/.claude/plans/harness-model-config-tester-08e22f.md`. Owner, 2026-10-07: "i'd like to have
this test/validate model vs used harness and installed harness to be for all 3 harnesses. So we
have harness, credentail provider and model - that should be somehow tested."

- **The `agent_view/model` tester asks each harness, through an optional `check_model` member.**
  Pi matches `--model` against its own catalogue, Codex against the account's list, and the Claude
  CLI passes any id to the API. Only the harness knows its truth, so a list kept here would drift
  (the qa_01 incident: `deepseek/deepseek-v4.1-flash` looked valid and was not).
- **Claude's check is `GET /v1/models/{id}`**: free, no tokens. Any answer other than 200 or 404 is
  `error`, never `ok` or `MODEL_UNKNOWN`, so an OAuth token the endpoint does not accept gives
  "could not check".
- **Network checks run in a child process.** An in-process HTTP client has per-phase timeouts, not a
  total deadline (DNS, connect, each header read). `subprocess.run(timeout=…)` kills and reaps the
  child, so the check ends at the deadline. The credential goes to the child on stdin.
- **The tester never calls `select_credential`.** It stamps `used_at` and takes a lease; the tester
  reads the pool with `list_credentials` and decrypts only the row a run would take.
- **CLI and TUI only.** `web` does not load module code, so the panel refuses local testers; a panel
  button needs a web→cron request (ROADMAP.md).
  *Amended 2026-10-10 by D-BACKEND-2.* `web` runs the tester in its own process.

## 2026-10-06 — Roles are rows; admin stays the one code with built-in admin operations

Plan: `~/.claude/plans/panel-roles-acl-tree-85c647.md`. Owner approval, 2026-10-06: "Instead of
seeing raw grants, we should see Roles tab and inside normal CRUD. Then in Role edit page we should
see beautiful tree of resources with checkboxes. You can, again inspire by Magento ACL."

- **A `role` table (`code`, `label`) replaces the hardcoded `("admin", "user")` and the two role
  CHECKs** (migration `050_role`). `user.role` and `role_grant.role` get foreign keys: `user.role`
  with no action (a role that a user has cannot be deleted — the DB enforces what the API says),
  `role_grant.role` with `ON DELETE CASCADE` (grants go with their role). The CHECKs are dropped
  because MySQL refuses an FK with a referential action on a column a CHECK names (ER 3823).
  Writers still check the code inside their transaction for a clear message; the FK is the backstop
  (errno 1452 → "unknown role", 1451 on delete → "N users have this role").
- **`admin` stays the one code with the built-in admin operations** (`users.manage`,
  `grants.manage`, `config.write`, `admin.read`, `credentials.manage`; `accounts.may`) and with
  every module-declared ACL resource. They stay not grantable, so a new role is a `user`-like role.
  Custom admin-like roles would make those operations grantable rows — a larger change to the trust
  model, left as a ROADMAP.md follow-up. The checks that compare the code `"admin"` (accounts,
  launches, the conversation service) keep working because `admin` is a seeded row with the same
  code.
  - *Reversed 2026-10-11 (D-ADMIN-ACL-1):* the five admin operations are gone; admin screens and
    their actions are grantable global leaves, and `admin` holds them all built in.
- **The code is never renamed; the label is.** The code is the key `user.role` and `role_grant.role`
  hold and the toolbox reads (`GRANTS_SQL`), so the toolbox needed no change.
- **One write per scope: `set_role_grants` replaces the role's rows at exactly one scope.** The
  panel tree saves in one request. A name that the view's workspace already grants is not inserted
  at the view. A row for a tool of a disabled module is outside the tree, so the write keeps it (it
  works again when the module is enabled).
- **The raw `/api/admin/grants*` routes are removed with no alias.** They were never in a release
  (the commit that added them is in no tag), so no shipped contract breaks (CODE-5). `grant:*` stays
  for the CLI.

## 2026-10-06 — The launch redeem checks the exact panel Origin only, not Sec-Fetch-Site

- **Problem.** `POST /launch` on the apps origin refused every browser launch on the default
  hosts. `localhost` is a top-level domain to a browser, so `panel.localhost` and `apps.localhost`
  are two sites, and the form post carries `Sec-Fetch-Site: cross-site`. The redeem accepted only
  `same-site` / `same-origin`.
- **Decision.** The redeem requires the exact panel `Origin` and no longer reads
  `Sec-Fetch-Site`. A page cannot forge `Origin`, so the exact match already proves the form came
  from the panel; `Sec-Fetch-Site` added nothing. A non-browser caller can set both headers, and
  the single-use exchange code stays the credential, as before.
- **Not changed.** Panel API writes (`security.write_allowed`) still need `Sec-Fetch-Site:
  same-origin`. Those requests stay on the panel origin.

## 2026-10-06 — Module skills carry YAML frontmatter; a `miniapp-build` skill

Plan: `~/.claude/plans/miniapp-agent-skill-0ca4e7.md`.

- **The problem.** An agent asked for a miniapp wrote an Express server with Jira credentials in
  env vars and never saved a version. The only agent guide, the generated `miniapp-ui` skill,
  covers the kit, not the lifecycle or the limits. And Codex never loaded it: Codex 0.160.0
  refuses a `SKILL.md` without frontmatter (`failed to load skill …: missing YAML frontmatter
  delimited by ---`), and `miniapp-ui` had none.
- **Every module `SKILL.md` starts with `name` + `description` frontmatter.** `name` equals the
  directory. `tests/unit/modules/skill/test_module_skills_contract.py` discovers every
  `src/agento/modules/*/skills/*/SKILL.md` and enforces it. `gen-skill.ts` emits it for
  `miniapp-ui`.
- **The registry reads `description` from the frontmatter**, and `skill:sync` also updates a row
  whose description changed with the same checksum: the description is derived, so a parser change
  moves it without a file change. No PyYAML: a leading `---` block, an inline value or a `>`/`|`
  block.
- **`miniapp-build` is hand-written and lives in `miniapps`**, beside the generated `miniapp-ui`.
  It points to `miniapp-ui` for the kit and copies no class list. `versioned_artifacts` does not
  name it (VA has no dependency on `miniapps`); its workspace guide states the VA-native fact
  instead: a version is static files, nothing in it runs on a server.

## 2026-10-06 — E9 chat UX: coalesced token streaming, run details as an ACL resource

Plan: `~/.claude/plans/e9-chat-ux-03532f.md`.

- **D-E9-5: partials are coalesced per run, then written by the one delta writer.** Claude
  (`--include-partial-messages`) and pi send text and thinking token by token. The mapper emits
  `assistant.partial` / `reasoning.partial`; the framework keeps one pending buffer per run and
  flushes it as one row every 250 ms or 4 KiB, and the writer commits at most 4 times a second
  plus one per 200 rows. The complete fragment (`assistant.text`, `assistant.reasoning`)
  supersedes the buffer of its kind; stream order decides segments. Redaction runs on the joined
  buffer and holds back a tail that could be a secret's prefix, so a token split across two
  deltas never reaches a row. A full queue drops partials silently (no gap marker: the complete
  fragment follows), and the sink keeps partials under half of the per-run budget. No table
  lock: rows take the thread's row lock in ascending id (D-E9-2) and AUTO_INCREMENT runs with
  `innodb_autoinc_lock_mode=2`. Proven at 250 parallel runs (`test_delta_scale.py`). Owner
  approval: D1, 2026-10-06 ("Make sure this is not trade off", RULES.md SCL-1).
- **D-E9-6: an operation a role can be granted is a module-declared ACL resource.** *Amended
  2026-10-12 by D-ADMIN-ACL-2: the list moved to the module's `acl.json` `operations`.* A module
  lists `acl_resources: [{id, title}]` in `di.json` (the Magento `acl.xml` pattern); the
  grantable set is the built-in `artifact.launch` plus every declared id, read from the module
  directories like `declared_tools()`, so `web`, the CLI and validation agree with no runtime
  registry. Admin has every resource built in. The conversation module declares
  `conversation.run_details` (prompts, tool input and output, model, tokens, job links). Owner
  approval: D4, 2026-10-06 ("by default only for admin role … assign this resource to any other
  role").

## 2026-10-06 — E9: one timeline for every conversation

Plan: `~/.claude/plans/e9-unified-conversations-552df5.md`.

- **D-E9-1: the store is `conversation_event`.** The PRD proposes `conversation_session`, a
  per-conversation `seq` and `conversation_source`. They are not added: `execution` already is the
  run row (job, attempt, harness session, model), the global `conversation_event.id` is a valid
  keyset cursor, and the source lives on `conversation` (`channel`, `external_ref`,
  `external_key`). The live path decodes the harness's stdout through the existing
  `StreamEventMapper` seam; reading native session files is deferred (ROADMAP.md).
  - *2026-10-22, AG-41 (Owner, plan §15 S5):* a conversation is keyed 1:1 by `thread_id` (conversation migration
    007), not by `external_key`, and its view is the thread's view. Every job of a thread - a
    panel reply into a channel conversation and a sub-agent in another view included - runs in
    the thread's one conversation. `external_key` is no longer written (ROADMAP.md removal row).
- **D-E9-2: a commit-ordered append.** The cursor is a global AUTO_INCREMENT, so two writers of one
  thread could take ids 10 and 11 and commit 11 first, and a reader at `id > 10` would never see
  10. Every insert goes through `service.append_event`, which takes the thread's row lock first
  (one `UPDATE conversation SET last_activity_at`, which also moves the idle clock). A writer of
  several threads locks them in ascending id. An AST test allows no second INSERT site.
- **D-E9-3 (proposal, the owner has not decided): channel threads and tool payloads are an
  admin's only.** A job that is not a panel turn gets a thread with no owner; only an admin reads
  it, and a non-admin gets 404. Tool `input`/`output` are stripped for a non-admin even in their
  own panel thread: a tool can return customer data the user holds no grant on. Admins already
  read every job's prompt and output (`/api/admin/jobs/{id}`); the timeline shows them a longer
  excerpt of the same data. Channel threads are read-only (409 `read_only`).
- **D-E9-4: the answer is the last assistant message.** A harness's `raw_output` is the final
  answer text (claude `result`, codex last `agent_message`, pi last assistant message), never the
  stream-json. That is what `job.output` stores and the answer bubble shows.

---

## 2026-10-05 — Panel display settings in an `admin` module

- **A core module, not `web` and not `core`.** The date format and time zone are panel meaning
  with their own Config tab, so they are an `admin` module (PLC-1 q7 in spirit) with no Python,
  shaped like `web`. Disabling it gives `display: null`, and the panel falls back to
  `toLocaleString()`.
- **`timezones` sits in `harness/options_source.py`.** That file holds the one `options_source`
  registry that `module:validate`, `config:set` and the Config screen read; the name is historical.
  A time zone list names no vendor (PLC-2).
- **`web` resolves `display` with the Config screen's resolver** (`admin/data.get_resolved_fields`),
  not the `launches.max_concurrent` path: it returns each field's `options` (the allowed set) and
  the module path (the `config.json` default for a value that is not an option). Enablement is
  read per request, as for `miniapps`, because the schema list is cached for the process.

---

## 2026-10-04 — Credential limits and re-login from the panel

Plan: `~/.claude/plans/web-admin-panel-improvements-664a27.md` (Phases 3–4).

- **D-PANEL-LOGIN-1: a key pair per login, not the shared key in `web`.** *Superseded
  2026-10-09 by D-BACKEND-1: `web` holds the key and encrypts the code with it.* A Claude re-login needs
  the code the admin pastes from the browser. `web` must not hold `AGENTO_ENCRYPTION_KEY`
  ([zero-trust.md](docs/architecture/zero-trust.md#what-the-backend-holds)), and a plaintext code in the
  DB would be readable by anything that reads the table for up to 15 minutes. So the cron worker
  makes an RSA-3072 key pair for each login, writes only the public key to `credential_login`,
  and keeps the private key in memory. `web` seals the code (OAEP-SHA256, at most 300 printable
  ASCII characters) and cannot open it again. A worker that dies loses the key, and the login
  fails `abandoned` — the admin starts a new one. The vendor CLI runs in cron, not in `web`,
  because cron already writes credentials and has the CLIs; the CLI gets a temp `HOME` and a
  minimal environment, never the cron environment.
- **D-PANEL-LOGIN-1: one save path.** The worker saves through
  `register_credential_and_dispatch`, the function `credential:register` uses (EVT-2), so the
  refresh lease, the encryption and `credential_register_after` are the same on both paths. A
  cancel or a sweep that lands before the save commits wins: the save is fenced on
  `status='verifying'`, and the credential row is locked before the login row on every path.
- **D-PANEL-LIMITS-1: vendor usage endpoints, read from cron.** `credential:limits` calls
  each vendor's usage endpoint with the stored credential (Claude and Codex OAuth usage,
  OpenRouter credits) every 10 minutes and stores the numbers; `web` only reads them. These
  endpoints are not public API: a failure stores `NULL` ("no data") and logs only the exception
  class, so a changed endpoint degrades the panel and never a run. A live check of each endpoint
  is a ROADMAP follow-up.

## 2026-10-02 — Admin TUI screens in the panel; the TUI stays the fallback

The owner asked (2026-10-02): "implement all screens from TUI admin in the React Mantine admin panel.
Leave TUI as fallback mechanism." Plan: `~/.claude/plans/tui-admin-screens-mantine-panel-0b52dd.md`.
*Amended 2026-10-10: the TUI is deprecated.*

- **D-PANEL-ADMIN-1: `web` reads config but never a secret value.** `GET /api/admin/config` sends
  `secret`, `is_set` and `source` for a secret field (one predicate, `config_schema.is_secret_field`,
  shared with the write side's `_prove_not_secret`) and never its value. The read path takes a
  secret's source from presence (ENV test, raw DB rows, `config.json`) and never calls the
  decryptor; dependent select options read each non-secret path with `get(path)` in place of
  `resolve_all()`. The TUI uses the same path, so it no longer decrypts to show `****`.
- **D-PANEL-ADMIN-1: what stays TUI-only.** Job replay and workspace build need the cron container;
  secret writes need the key (*reason amended 2026-10-09, D-BACKEND-1: `web` holds the key;
  secret writes stay TUI-only by choice*); `CONFIG__*` ENV is in the cron store only; a `local` tester would load
  module code into `web`. The panel shows each one with the CLI command or a hint
  ([docs/cli/admin.md](docs/cli/admin.md)). No error text from a subprocess or the toolbox (a
  credential's `error_msg`, a tester's ERROR message) goes to the browser: the panel gets
  `status`/`error_source`, or a fixed message per tester code. Job content (`prompt`, `output`,
  `error_message`, cut to 500 chars as in the TUI) is shown to an admin; this exception waits for
  the owner's confirmation.
  *Amended 2026-10-10 by D-BACKEND-2:* the panel runs `local` testers; the TUI is deprecated, and
  each remaining action has a CLI command.
- **D-PANEL-ADMIN-2: `web` mints the tester's `internal_rest` capability on the server side.** It
  calls `config_test.run_config_test`, which mints a two-minute `internal_rest` token for one
  `/config-test` request and revokes it. The token never reaches the browser; the route is
  `config.write`, admin only.

## 2026-10-01 — E8 composable frontend: a static panel, one token source, an immutable miniapp kit

- **The panel is static files on `proxy`, mounted read-only from the installed package.** No Node
  process at runtime, no new image: the built `framework/web/panel` and `framework/web/miniapp-ui`
  ship in the wheel and `proxy` mounts them like every other service mounts package code, so
  `agento upgrade` brings the new panel. `web` stays the API only; the panel origin sends just
  `/api/*` and `/health` to it.

- **One token source for the panel and miniapps.** `packages/miniapp-kit/src/tokens.ts` generates
  `agento-ui.css` and builds the Mantine theme. The presentational components render the same
  `.ag-*` markup a miniapp writes by hand, and a story asserts the computed styles of the panel card
  and the miniapp card are equal in light and dark. Mantine is kept to the shell, modal, tabs and
  notifications, where a11y behaviour is costly to rewrite.
  - *2026-10-02, reversed with owner approval* ("ok, lookbook w Storybooku, rób cały plan", "nic
    nie jest jeszcze wydane"): the source is now the Mantine theme (`packages/ui/src/theme.ts`),
    so the panel looks like ui.mantine.dev. `packages/miniapp-kit/scripts/tokens.ts` resolves the
    theme's CSS variables to literals and emits them under the `--ag-*` names, so the agent-facing
    CSS names no vendor. `Button`, `StatusBadge`, `TextField`, `SelectField` and `DataTable`
    render Mantine components with the same props; the cards, headers and states stay `.ag-*`. The
    "same markup" proof becomes a parity story (`Acceptance/Mantine parity`) that compares the
    computed styles of each Mantine component and its `.ag-*` twin in light and dark, so a theme
    change or a Mantine upgrade the kit does not follow fails a test. Kit 1.0.0 was re-cut. The
    ui.mantine.dev patterns (MIT) are copied into `frontend/lookbook/` as a Storybook catalogue,
    not as exported components.

- **A released kit version is immutable.** `/_ui/<version>/` is served `immutable`, so its bytes
  can never change under a cached URL: the released copy is committed and the build fails on a
  difference. A change is a new version; old versions stay served, so a miniapp never restyles
  without its author.

- **The kit's bridge is the E6 SDK, byte for byte.** One implementation of the origin and
  `event.source` checks, not two that can drift.

- **A miniapp opens in a window, not an iframe.** The E6 SDK needs `window.opener`, and a window keeps
  the app's DOM and the panel's in separate browsing contexts. The window is reserved in the click
  handler (or the browser blocks it), and the exchange code goes only into a form POST.

- **Module screens are core-only and gated by the module's own probe.** A user or PyPI module never
  ships JavaScript into the panel origin. With no module-list API, a screen shows only while a GET the
  module owns answers 2xx — a disabled module answers 404, so this fails closed.

- **Import boundaries are an AST test, not dependency-cruiser.** dependency-cruiser refused the Node
  version in use; `ts.preProcessFile` over the module panels and shared packages checks the same
  graph with no new dependency.

- **Stories are tests through `@storybook/addon-vitest`**, not the separate test-runner: every story
  renders, runs its `play` and fails on an a11y violation inside the same `vitest run`.

## 2026-09-28 — E3–E5: the job-type contract, the outbox, and the four execution protocols

- **A job type is declared in a module manifest, never in a framework enum (§4.2).** The framework
  resolves `agent_type` through a registry the modules fill, so `conversation` naming its own type
  costs the framework no knowledge of it (PLC-2). The column widened to `VARCHAR` (migration `043`)
  for the same reason: an `ENUM` is a framework-side list of every module that will ever exist.

- **The consumer reaches a module table through an outbox, never directly (§6.4.1).** The consumer
  runs in the cron container and its transaction cannot name `conversation_event` without the
  framework knowing a module's schema. So it writes `job_event_outbox` — framework-owned, module-
  agnostic — and `conversation:relay` moves those rows into threads. **One** relay process, by
  contract: two would interleave and invert the order that `conversation_event.id` is supposed to
  give a thread. `UNIQUE (source_kind, source_id)` on the event table is what makes the relay
  idempotent, so a crashed tick re-runs instead of duplicating.

- **Four seams, not one execution hook (§5.1–§5.3, §8.2).** `ExecutionIdProvider`,
  `ExecutionFinalizer`, `ResumeSessionResolver` and `ExecutionDeltaSink` are separate because they
  fire at different moments and a module may want one without the others — a module that records
  executions need not also stream deltas. Each seam holds **at most one** implementation, checked by
  one generic validator: two finalizers would each believe they owned the terminal write. Every seam
  falls back to today's behaviour when nothing registers it (MOD-2), which is what lets the whole
  `conversation` module be disabled.

- **The framework never parses a harness's stream format.** The delta path asks the harness through
  an optional `stream_event_mapper` and carries the result over a bounded queue to the module's sink;
  the framework side holds no SQL and the module side holds every `INSERT`. An import-layering test
  enforces it. Three things must all be true or a run streams nothing extra: a registered sink, an
  `execution_id`, and a harness that declares the mapper. Any one missing attaches no callback, so
  nothing is buffered and nothing is dropped.

---

## 2026-09-28 — E3–E5: the panel paths are `/api/conversation/threads…`, not `/api/conversations/…`

The PRD and the plan both write the routes as `/api/conversations/{id}` while also calling them
"a **module** route under the conversation prefix (§11)". The two cannot both hold, and §11 is the
one that is a rule: a module owns `/api/<its own module name>/` and nothing else
(`framework/route_rules.py`), which is what keeps one module out of another's URL space and out of
every built-in path. The module is named `conversation`, so:

- the prefix is `/api/conversation/` — singular, because the module directory is;
- the prefix ends in `/`, so a route needs a segment under it: there is no `/api/conversation`
  collection route to declare. `threads` is that segment.

Renaming the module to `conversations` to recover the PRD's spelling was rejected: the name is also
the config namespace (`conversation/retention/*`), the event prefix and the module directory, so the
URL's plural would be paid for in every other contract. The alternative — exempting this module from
the prefix rule — trades a URL's spelling for the rule that bounds every module's reach.

So the shipped paths are `/api/conversation/threads`, `/api/conversation/threads/{id}`,
`…/{id}/messages`, `…/{id}/messages/{message_id}/unblock`, `…/{id}/events` and `…/{id}/events/stream`.
Nothing has shipped under the other spelling, so there is no compatibility route to keep (CODE-5).

---

## 2026-09-28 — E3–E5: migration numbers, and E7 as a prerequisite of E4

- **Framework migrations `043`–`047` belong to this epic; E7 starts at `048`.** Both neighbouring PRDs
  defer: E6 takes no framework numbers (`PRD-E6…md:65` — its own tables live in its module sequence),
  and E7 says explicitly (`PRD-E7…md:450`) that "PRD E3–E5 §3.4 is the controlling list … and takes
  `043` onward for all of them". Coordinating the range once, here, is what stops two epics from
  writing `043` in parallel branches and discovering it at merge.

- **E7 §4.3.1 and §8.1 are prerequisites of the E4 slice, not later integrations.** E4's gate needs
  `job_stop_request`, all three of its acknowledging paths (the consumer monitor, the pre-spawn status
  re-check, the stop-request pass) and the `admin_audit` migration in place; without them a paused
  turn cannot be proved unblockable end to end. The dependency runs that way round because this epic
  owns the `ExecutionFinalizer` seam and E7 calls it, not the reverse.

- **The §4.5 audit row is written inside the unblock transaction, never by an observer.** Observer
  failures are swallowed and logged (`framework/event_manager.py:40-50`), so an audit row dispatched as
  an event is an audit row that can silently not exist. E7 calls the framework's audit writer from
  inside `service.unblock()`'s transaction; the two commit together or neither does.

- **E3–E5 ships first; the unblock route carries no audit write today.** `service.unblock()` is
  implemented, guarded, evented and tested here, and `conversation` writes **no SQL against
  `admin_audit`** — a test greps the module for it. `admin_audit`, its writer and its retention are
  framework-owned (PRD E7 §14: "one table several components write") and `conversation` therefore
  declares **no** E7 dependency in `sequence` (MOD-1). When E7 §8.1's migration lands it adds one call
  from `service.unblock()` to the framework's transaction-aware writer, on that transaction's own
  cursor, with `meta = {conversation_id, message_id}`. This is ordering, not a runtime branch: there is
  no "does the table exist?" check anywhere in the code.

---

## 2026-09-27 — E6 miniapps: shares in the artifacts server, one path parser, core-dependency imports

- **S1: shares are checked by the `artifacts` server, not by `web`.** Owner decision, answered
  "A: artifacts server (Recommended)". The server already holds the scrypt sidecar it verifies
  against and has no DB or secret; routing shares through `web` would put a Basic credential and a
  launch credential behind one service, which PRD E6 §9 keeps apart. A share origin is
  `<token>.<AGENTO_SHARE_HOST>`, one per share (§9.1). `proxy` rewrites it to `/s/<token>/…`; the
  record `published/.shares/<token>` names the artifact, and the server serves it only when that
  artifact's `.auth` sidecar names the same token back, so a stale record opens nothing. `web`'s
  `/internal/authz/share` is gone. The artifacts server does its own SEC-12 limits (failures per
  address, requests per credential) because it is plain `node:http`.
- **One parse per request path (PRD E6 §6.2).** `web` parses the raw `X-Forwarded-Uri` once
  (`web/app_path.py`), decides on it, and returns the canonical path in `X-Agento-Upstream-Path`;
  `proxy` fetches exactly that path. The artifacts server routes on the raw request target
  (`server/served-path.js`), never on `new URL()`, which resolves `..` and `%2e%2e` before a check
  can see them. Both refuse dot segments, encoded separators, backslashes and dotfiles. There is no
  `current` route on the apps origin: a launch resolves `current` in the panel and pins it.
- **Retention and launches share one MySQL named lock**, `va_ret:` + sha1(code) (fixture
  `tests/fixtures/retention_lock_v1.json`). The prune takes it without waiting and skips when busy;
  `create_launch` waits 5 s and answers 503. A named lock belongs to a connection and survives
  COMMIT, so the prune does the acquire, the live-launch query, the deletes and the release on one
  borrowed connection.
- **Contract vs reality: a core module may import a core dependency's `toolbox/` files.** The
  guard `tests/module-toolbox-imports.test.js` forbade any module toolbox file importing outside its
  own module. `miniapps` needs `versioned_artifacts`' `service.js` (the only code that may reach the
  Git backend, so re-implementing the read would break that boundary), `paths.js`, `audit.js`,
  and `errors.js`. Evidence that the path resolves in the containers: both
  `docker/docker-compose.dev.yml` and the generated template mount every core module under one
  parent, `/app/modules/core/<m>`. The exception is narrow: core module → a core module listed in
  its own `sequence` (MOD-1), `toolbox/` files only. A user module (`app/code/`, mounted at
  `/app/modules/user`) still may not.
- **The role-grant rule is framework mechanism (PLC-4).** The `session` checker (`web`) and the
  `launch` checker (`miniapps`) both bound a capability by the user's grants, so the SQL moved from
  `web` to `src/agento/toolbox/capability.js` (`GRANTS_SQL`, `grantsFor`). The verifier hands every
  checker `grants(role, kind)` bound to the capability row's own scope (TBX-4: from the call
  context, not an import); a checker without it refuses.
- **The toolbox honours `module:disable` (MOD-1).** It mounts `app/etc` read-only and
  `scanModules()` drops a module set to `false` in `modules.json` (absent file or key, or an
  unparseable file, mean enabled, as `module_status.is_enabled`). So a disabled module loads no
  toolbox code: no tools (next MCP session), no auth sources or REST routes (next toolbox start).
  This applies to every module, not only miniapps. `web` also reads the file per request for
  miniapps, so a launch is files-only, an action is 404 and the catalogue is empty at once, with
  no toolbox restart.
- **Activation is operator-only and has no event.** *Amended 2026-10-11 by D-MINIAPP-2: an admin
  approves per (artifact, view) through `web`.* It happens in the toolbox (Node), which has no
  event mechanism; it writes a `versioned_artifact_audit` row. A tool would let a self-asserted
  `agent_view_id` decide what a user's browser may call.
- **The launch spec is a tool (`miniapp_get_launch_spec`), not an event or a seam in `web`.**
  *Superseded 2026-10-11 by D-MINIAPP-2: the tool is removed; `web` reads the approval row.*
  `web` never runs `bootstrap()`; the answer it needs is one protocol call (EVT-8), made with the
  user's own `user_session` capability, so a user without the grant gets a files-only launch.

---

## 2026-09-26 — Toolbox rate limits: failures per address, requests per capability

- **`express-rate-limit`, declared directly.** It was already installed through the MCP SDK, and
  CodeQL's missing-rate-limiting check recognizes it. A hand-written limiter would not clear the alerts.
- **Mounted once with `app.use()` before every route**, so module REST routes, invoke and a route
  added later are limited too. Answering the five routes CodeQL named would leave the rest.
- **Two keys.** All sandbox runs share one container address, so an address limit on every request
  would let one agent throttle the others. The address limit counts only 401/403 (60/min): that
  bounds a random-token flood, where each token would get a new bucket. Authorized traffic is limited
  per capability (600/min), keyed by the token's SHA-256, never the raw token.
- **Constants, no env knob.** The capability limit is per run, so `AGENTO_CONSUMER_MAX_WORKERS` does
  not change it.
- **Not changed:** *Amended 2026-10-11 by D-MINIAPP-2: `artifact:auth` now runs in cron through
  `/admin`, and `--show` is removed; it still prints a new password once.* CodeQL's clear-text-logging alerts on `artifact:auth` (printing the credential
  once on stdout is that command's purpose, the same rule as a minted capability) and the
  missing-rate-limiting alerts on the test-only server in `tests/sse-transport-auth.test.js`.

---

## 2026-09-26 — scrypt key derivation for stored secrets

- **Problem.** The AES key for every `obscure` config value and every `credential` row was a bare
  `SHA-256(AGENTO_ENCRYPTION_KEY)` — no salt, no work factor. One stolen database plus a wordlist or a
  precomputed table recovers the passphrase, and one derived key opens every row. CodeQL reported it as
  `py/weak-sensitive-data-hashing` and `js/insufficient-password-hash`.
- **Fix.** Derive the key with **scrypt** (N=2^14, r=8, p=1, 16-byte random salt per value) and store
  `aes256s:{salt}:{iv}:{ciphertext}`. scrypt over PBKDF2 because memory hardness (16 MiB per guess) is
  what defeats GPU cracking; both `hashlib` and Node's `crypto` ship it, so no dependency is added.
- **Per-value salt, with a cache.** A shared salt would let one derivation open every row. The cost of a
  per-value salt is one derivation per distinct salt, so both implementations memoize by
  (passphrase, salt) — `bootstrap()` decrypts many values in one process.
- **Migration.** `decrypt` still reads the legacy `aes256:` prefix, so a deployment keeps working the
  moment the code lands; the `core/RekeyToScrypt` data patch then re-encrypts `core_config_data`
  (`encrypted=1`) and `credential.credentials` on the next `setup:upgrade`. Nothing writes the legacy
  format any more. Upgrade order matters: the toolbox must be restarted before cron runs the patch,
  because an old toolbox cannot read a rekeyed value. The legacy read path and the patch are
  **obsolete in 0.18.0** — by then every deployment that upgraded has been rekeyed. Upgrading
  across that boundary without passing through a release that ran the patch is not supported.
- **Both languages change together.** Python encrypts and the toolbox decrypts the same rows, so the
  parameters are duplicated in `framework/crypto.py` and `toolbox/crypto.js`; changing one alone makes
  every stored value unreadable by the other container.

---

## 2026-09-25 — One tracked RULES.md with permanent rule IDs

- **Problem: three roles read three rule sets.** The implementer read AGENTS.md, the reviewer read an
  untracked `agento-code-review/RULES.md` (different in each clone), and the triager read CLAUDE.md and
  docs. About half of review findings cited no rule, and 3.3% cited AGENTS.md. Loop rounds per task went
  from 5.25 (June) to 11.7 (August); findings that came back in a later round went from 31% to 49%.
- **Fix: one tracked `RULES.md` at the repo root.** Every role reads it. AGENTS.md keeps facts (how the
  system works) and points to it; the skills point to it and keep no copy. Each rule has a permanent ID
  and a tier (P0 security, P1 architecture/correctness, P2 hygiene). Findings, triage, and comments cite
  the ID, never a line number, so a citation survives an edit.
- **Two review principles close the churn loop.** "Judge the change, not the repo": an old violation
  is reported once as `DEBT` and does not block. "Decisions are binding": a dated entry in this file is
  approved design, so a finding against it needs new evidence.
- **Tiers do not gate the verdict.** A "P2 does not block" gate was replayed on 44 past rounds: it saved
  2, and one of those would have approved a round one step before the reviewer found a P0.
- **New plan rules:** `EVT-1` (a plan names the event for each state change, or says why none) and
  `PLC-1` (placement questions: framework, core module, or user module). `PLN-1` (each runtime fact in a
  plan has proof, or is an `ASSUMPTION` with a spike step) had the largest effect in the replay.
- **Owner approval:** Marcin Klauza, 2026-09-25 — approved applying the drafted rules and loop changes
  ("Apply all"), on main first, with `RULES.md` at the repo root.

---

## 2026-09-25 — Harness native-config passthrough (AG-27)

- **Problem: every harness CLI setting needed its own Agento field.** An agent reached the internet
  through Claude's built-in `WebSearch` (AI-238) although the deployment routes all network access
  through the Toolbox. Blocking it means writing `permissions.deny` into Claude's `settings.json` —
  a key Agento never modelled — and the same class of gap exists for every key each CLI adds.
  Modelling them one by one is endless, and every model is a translation that drifts from the CLI.
- **Fix: one raw blob per harness, in the harness's own native format.** `claude/settings` (JSON →
  `.claude/settings.json`), `codex/config` (TOML → `.codex/config.toml`) and `pi/settings`
  (JSON → `$HOME/.pi/agent/settings.json`). Each adapter parses its own format and deep-merges the
  operator's blob **over** the block Agento generates, so the operator wins on a collision and a
  generated key the blob does not mention survives. No Agento-side vocabulary, no drift.
- **The field lives in the harness module, not in `agent_view`.** Declared in that module's own
  `system.json` and allow-listed in its `di.json` `runtime_config_fields`, so it arrives through the
  existing `HarnessRunContext.harness_config` / `prepare_workspace(..., harness_config=…)` seam. An
  `agent_view/claude/*` entry would put a harness name into the `agent_view` module — CLAUDE.md
  principle 6. `runtime_config_fields` also refuses an `obscure` field by construction, which is why
  every field description says: never put a credential here.
- **A malformed blob fails the workspace build.** Parsing it and moving on would mean an operator's
  deny-list silently absent — exactly the AI-238 failure mode, dressed as working configuration.
  This also changes legacy `agent_view/claude/permissions`: an invalid value there used to be logged
  and skipped and now raises. Breaking for a deployment holding a bad value, deliberately so; the
  remedy is in `docs/modules/claude.md` and `CHANGELOG.md`. That legacy value also moved from
  `.claude.json` to `.claude/settings.json`, because Claude ignores `permissions` in `.claude.json`
  — it never had an effect where it was written.
- **Codex keeps `--dangerously-bypass-approvals-and-sandbox` unless the operator sets
  `sandbox_mode`.** The flag overrides `config.toml` wholesale, so a passthrough alone would be dead
  for Codex; dropping it unconditionally would depend on an unverified claim. Dropping it exactly
  when the operator expressed a sandbox intent keeps today's behaviour byte-identical by default and
  makes the block effective when asked for. Agento correspondingly generates **no** `sandbox_mode`
  or `approval_policy` of its own: the build dir is also the HOME an *interactive* `agento run`
  uses, so writing "never ask, full access" into the file would silently remove that session's
  approval prompts — a mode the CLI flag, not the file, had always decided. **The empirical check did not run**: no Codex
  credential in the pool is accepted by the backend (`403 Forbidden` from
  `chatgpt.com/backend-api/codex/*`), on the previously pinned 0.137.0 and on 0.157.0 alike, so the
  probe ends before any command executes. So whether `exec` honours `sandbox_mode` from the file,
  and whether the OS sandbox blocks network in that image, are **unverified** — documented as such
  rather than claimed. The reporter observed it on 0.145.0. Removing the flag unconditionally waits
  on that re-verification.
- **Every command-building path must carry the resolved dict.** Three of five
  `HarnessRunContext` sites passed none (`framework/replay.py`, `framework/cli/runtime.py`,
  `agent_view` `runtime:show`), so the bypass flag would silently come back on exactly the paths an
  operator uses to reproduce a run — and `pi/builtin_tools` was already being lost there. An AST
  guard test with an empty allow-list closes the class instead of the three instances. `replay` now
  **refuses** a job with no `agent_view_id` rather than emit a command that may differ from the run.

---

## 2026-09-25 — One tracked RULES.md with permanent rule IDs

- **Problem: three roles read three rule sets.** The implementer read AGENTS.md, the reviewer read an
  untracked `agento-code-review/RULES.md` (different in each clone), and the triager read CLAUDE.md and
  docs. About half of review findings cited no rule, and 3.3% cited AGENTS.md. Loop rounds per task went
  from 5.25 (June) to 11.7 (August); findings that came back in a later round went from 31% to 49%.
- **Fix: one tracked `RULES.md` at the repo root.** Every role reads it. AGENTS.md keeps facts (how the
  system works) and points to it; the skills point to it and keep no copy. Each rule has a permanent ID
  and a tier (P0 security, P1 architecture/correctness, P2 hygiene). Findings, triage, and comments cite
  the ID, never a line number, so a citation survives an edit.
- **Two review principles close the churn loop.** "Judge the change, not the repo": an old violation
  is reported once as `DEBT` and does not block. "Decisions are binding": a dated entry in this file is
  approved design, so a finding against it needs new evidence.
- **Tiers do not gate the verdict.** A "P2 does not block" gate was replayed on 44 past rounds: it saved
  2, and one of those would have approved a round one step before the reviewer found a P0.
- **New plan rules:** `EVT-1` (a plan names the event for each state change, or says why none) and
  `PLC-1` (placement questions: framework, core module, or user module). `PLN-1` (each runtime fact in a
  plan has proof, or is an `ASSUMPTION` with a spike step) had the largest effect in the replay.
- **Owner approval:** Marcin Klauza, 2026-09-25 — approved applying the drafted rules and loop changes
  ("Apply all"), on main first, with `RULES.md` at the repo root.

## 2026-09-25 — E2 panel, sessions, launches and RBAC

Contract deviations (PRD E2 / E1.5 against the code, built as below):

- **The `session` checker receives the capability's scope.** A session is not scoped to a view, the
  capability row is. The verifier calls `check(sourceId, {capability_kind, workspace_id,
  agent_view_id, query})`, and the checker computes the role's permitted tools for that scope. It
  does not echo a stored list.
- **Visibility is per role, not per user.** With two roles the PRD's `role → grants` model gives
  per-role visibility. Per-user grants are a follow-up.
- **The exchange code is a POST form field, not the `code` query parameter.** A one-time code in a
  URL reaches history, a `Referer` and logs, and a prefetch or a scanner can consume it. The panel
  submits a form to `https://apps…/launch`; there is no GET route. The `code` log redaction stays.
- **No manifest seam in E2.** `launch.manifest_fingerprint` and `allowed_actions` are NOT NULL; E2
  writes `sha256("")` and `[]`. An event would need `bootstrap()` in `web`, which would resolve every
  module's config, and a veto observer that fails to load would fail open. E6 designs the seam.
- **`current` resolves through the toolbox.** *Amended 2026-10-11 by D-MINIAPP-2: a launch
  resolves the approved version through the toolbox `/admin` endpoint; no tool grant is needed.*
  `POST /api/launches` calls
  `versioned_artifact_get_current` with a `user_session` capability instead of mounting the store
  into `web`. So a launch needs that tool grant **and** the `artifact.launch` operation grant in the
  scope, and the tool must be enabled there.

Choices:

- **The redeem needs no proxy secret.** The exchange code (30 s, once, hashed) is the credential; the
  redeem also requires `Origin` = panel and a form body.
- **Panel cookie `SameSite=Strict`, launch cookie `SameSite=Lax`.** The launch cookie must survive the
  top-level navigation after the cross-origin form post.
- **The CSRF token is HMAC-SHA256(session token, `agento-csrf`).** Nothing to store, and a page that
  cannot read the HttpOnly cookie cannot compute it.
- **One atomic `UPDATE … JOIN user` redeems.** `rowcount == 1` wins; concurrent redeems give one token.
- **Deny responses clear dead launch cookies.** Caddy returns the `forward_auth` deny response,
  `Set-Cookie` included, to the client (measured in the Task 0 spike).
- **Launch eviction orders by `created_at`, which has 1 s precision.** Ties break by id. A sequence
  column is a follow-up if exact order ever matters.
- **Launch ids are 32 hex characters**, so each launch cookie name is fixed-length and a bad name is
  refused before any DB read.
- **Login throttle is in-process** (10 failures per username per 15 min). A DB-backed throttle when
  `web` runs more than one replica.
- **`config_write.write_config` vs `save_config`.** `write_config` is the shared commit-and-dispatch
  step (`config:set`, admin TUI); `save_config` adds validation and the not-a-secret proof that the
  panel needs, because `web` holds no encryption key. The admin TUI skips value validation because
  tool gate keys have no schema.
- **Every access write locks its `user` rows in one ordered `SELECT … FOR UPDATE`**, and
  `create_launch` locks the user row and re-checks the grant in the same transaction, so a launch
  racing a role or grant change is either refused or revoked with it.
- **Operator seeding for launches** (Task 0): *Amended 2026-10-11 by D-MINIAPP-2: `artifact:init` is
  removed; an agent creates the artifact (O-3).* `artifact:init --source` runs on the host, and the view
  needs `versioned_artifacts/allowed_artifacts` plus `tool:enable` for `versioned_artifact` and
  `versioned_artifact_get_current`.

---

## 2026-09-25 — E1.5 platform foundation: Caddy proxy, secret-authenticated subrequests, string version ids

- **Caddy, not nginx.** `forward_auth` is the `auth_request` subrequest, `tls internal` terminates
  TLS with no certificate step, and the log `filter` encoder redacts query values. nginx needs a
  `map` per redacted parameter and has no internal CA.
- **The subrequest carries a secret, not a network position.** `web` shares `agento-net` with
  `sandbox`, so being reachable proves nothing. The proxy's entrypoint writes a random secret into the
  `proxy-internal` volume, which only `proxy` and `web` mount; `web` reads it per request, so start
  order does not matter. The proxy sets it only inside `forward_auth`, never on a forwarded request.
- **The `X-Agento-*` header namespace is the proxy's.** The proxy strips every client header in it,
  so any header the proxy adds later is protected by the same one rule.
- **The error log is redacted too.** Caddy's `http.log.error` logger writes the raw URI when an
  upstream fails; a global logger with the same `cap`/`code` filter covers it. Measured, not assumed.
- **The artifacts host port is removed with nothing in its place.** Previews and Basic-auth shares
  go dark until E2/E6 implement the decisions behind `/internal/authz/{app,share}`. A second,
  unauthenticated path to the same files would make that authorization worthless.
- **`app_version_id` is `VARCHAR(64)`** (`042`). A VA version id is a string; `036`/`037` declared
  `BIGINT`. The verifier checks a bounded string, not the VA grammar — that belongs where the id is
  made. The shared fixture is held to the grammar by the Node suite.
- **`role_grant` has no exactly-one-scope CHECK.** MySQL 8.0 refuses a CHECK on a column with an FK
  referential action (ER 3823), and the cascade is what removes grants with their agent_view. Writers
  set exactly one scope; readers treat both or neither as no grant.
- **The fixture's table rows are data only.** Nothing maps a `user`/`launch` row into an auth source
  yet (that is E2), so no mapper ships; the integration test inserts the rows against the real schema.

---

## 2026-09-24 — E1 toolbox auth: one dispatcher, per-call checks, TTL config in `core/auth/*`

- **Every tool call goes through one `executeTool()`.** The MCP SDK validates arguments before a
  per-tool handler runs, so an invalid call would never reach our code and go unaudited. We replace
  the SDK's `tools/call` handler with the dispatcher; the SDK keeps `tools/list`.
- **The audit row is written first.** A failed insert answers `unavailable` and runs nothing. The row
  holds a SHA-256 of the arguments, never their values.
- **Single use is one `UPDATE … WHERE consumed_at IS NULL`.** The row count decides the winner; no
  lock and no second store of bearers.
- **Strict argument validation** (`z.object(...).strict()`): an unknown key is `invalid_arguments`.
  This is stricter than the SDK default, which drops unknown keys without an error.
- **TTL bounds live at `core/auth/*`, not `auth/*`** (the PRD's path). A config path starts with its
  module, and the framework's module is `core`. Hard ceilings are in code; config can only narrow.
- **`/mcp` gets the token in a header; `/sse` keeps `?cap=`.** An SSE client sends no headers, so the
  query path stays for it, with a 4 h ceiling for any token that may travel on `sse`. New MCP tokens
  are `["http"]`; the migration backfill gives legacy rows both transports on the same 4 h clock.
- **Source checkers come from modules.** A module exports `authSources`; the toolbox collects them at
  startup and drops a kind that two modules claim. E1 ships none, so user kinds fail closed.
- **`on_behalf_of` is always null** until something verifies delegation; a non-null value is refused.
- **Invoke builds the tool registry per request.** It costs about 0.5 ms, so there is no cache.
- **Enabling a tool takes effect in the next MCP session**, not in the open one. Disabling takes
  effect on the next call. Widening an open session would run `register()` for tools the scope does
  not grant.
- **Thrown tool errors reach the caller as a fixed `tool failed`.** A thrown message can quote an
  upstream response body; the log gets only the error class. An `isError` result is the tool's own
  answer: MCP passes it to the agent as before E1 (the agent needs "issue not found" to recover),
  and invoke drops it, so a browser or miniapp caller gets only the error code.

## 2026-09-24 — E0 contracts for panel, toolbox and miniapps

E0 fixes the shared semantics so E1–E7 can start without re-deciding them. The detailed PRDs are
intentionally **not** in this repo (owner decision) — they live beside it, outside version control.
Each decision below stands on its own.

### Identity and capability

- **`kind` is kept and `actor` is added beside it, not in place of it.** Existing `toolbox_capability`
  rows migrate without a rewrite. `kind` describes a token's *purpose*; it never stands in for who the
  caller is.
- **Per-kind actor invariants, never a default.** A blanket `actor = agent` would label the platform's
  own viewless `internal_rest` config-test capability an agent. Each legacy kind gets one fail-closed
  row of required and must-be-null fields; a row whose claims cannot be derived fails verification. A
  permissive default on an identity field is exactly the failure the field was added to prevent.
- **Legacy `internal_rest` maps to one reserved subject constant** (`service:legacy-internal-rest`),
  not a per-row guess and not a rejection. `035_toolbox_capability.sql` stores no component identity,
  so the row cannot say which service issued it; rejecting breaks live callers and inventing a subject
  is fabrication. The constant is allowed a fixed endpoint set, no delegation and no app scope, and it
  retires by TTL expiry — no drain step.
- **The auth context is verified once and carried in one structure, not re-derived per transport.**
  MCP and HTTP must not drift on what a caller is allowed to be.

### Transport

- **`?cap=` stays as an MCP-client compatibility path while `Authorization` becomes the runtime path.**
  The SSE transport hands the client a bare URL which the client posts to verbatim with no headers, so
  a header-only `/messages` would 401 every legitimate SSE client. Removing the query path first breaks
  clients that cannot set headers.
- **Transport is a capability claim, not a property of the request.** A bearer moves freely between a
  header and a query string, so "query tokens get a shorter TTL" is unenforceable as a request
  property. Tokens carry an explicit `allowed_transports`, checked per endpoint, with no default —
  missing or empty fails verification once the migration backfill has run.

### Miniapps, artifacts and origins

- **Miniapps is a separate module over Versioned Artifacts, not a VA feature.** VA stays free of user
  and RBAC concepts: it owns files, drafts, versions and the `current` pointer; Miniapps owns the
  manifest, user access, launch and actions.
- **Miniapp files are authorized by a reverse-proxy subrequest to the Web API**, rather than by moving
  file serving into Python. That keeps the artifacts service credential-free and keeps a single
  authorization source. The apps origin serves **only** immutable `/v/<id>/` paths — `current` is resolved once, by
  authenticated launch creation on the panel origin, and pinned on the launch. Keeping a `current` route on the apps
  origin would break launch pinning and cannot be repaired by a proxy rewrite: concurrent launches each set their own
  `Path=/` cookie, so the credential is ambiguous, and it is opaque to the proxy anyway, so the pinned version is not
  knowable before the authorization subrequest that validates it.
- **The artifacts service loses its published host port when E6 activates.** An authorization layer
  with a second, unauthorized path to the same bytes authorizes nothing.
- **One apps origin shared by all miniapps, separate from the panel origin.** Owner decision, waiving
  PRD E0 §6 requirement 5 (app↔app isolation). The panel/apps split is what stops agent-generated code
  from **reading** panel data — responses, DOM, session cookie — and is not negotiable. It is not write
  protection on its own: sibling subdomains are same-site, so `SameSite` does not stop an apps page
  causing a credentialed panel request. Writes are blocked by separate CSRF controls, which are part
  of the same decision, not an optional extra. App↔app isolation is traded for one DNS name
  and one certificate, and is only valid while every artifact reachable from one session is one that
  user could open anyway. Upgrade path (per-artifact origins) is in ROADMAP.md.
- **Artifact codes are path segments, not host labels.** The shared apps origin therefore needs no
  DNS-safe identifier, no host→artifact mapping and no sanitising step. The VA grammar
  (`toolbox/paths.js`) allows 64 characters and a trailing hyphen, both illegal in a DNS label — which
  is also what blocks the per-artifact-origin upgrade.
- **The Basic-auth share gets its own origin, mandatory for E6.** Browsers attach cached Basic
  credentials automatically per origin, so sharing an origin with agent-generated scripts would put
  those credentials inside the miniapp trust domain. This is a credential boundary, and it is not
  covered by the two-origin decision above. The share origin grants no CORS permission to the panel or
  apps origins. Shipping without a separate share origin needs a new explicit owner waiver.
- **Shares need one origin *per share*, not one share origin.** Share content is agent-authored HTML
  and JavaScript served behind a single fixed Basic realm, and browsers replay cached Basic
  credentials per origin+realm — so one shared share-origin lets script in one share read another
  share's DOM and fetch its files with its credentials. The label is an opaque generated **share
  token**, not the artifact code, so unlike the apps-origin upgrade this is not blocked on the VA
  code grammar. The single-origin fallback is a separate, explicit waiver.

### Sequencing

- **The platform foundation is front-loaded into E1, as E1.5.** All Compose changes and the framework
  schema the contracts already pin to field level (`user`, `session`, `launch`, `role_grant`, the
  `toolbox_capability` columns) ship once, in one track, before E2/E3–E5/E6 fan out. The two things
  this removes were never real dependencies — a generated Compose file and a single global migration
  sequence are *collision hazards*, not dependencies, and serializing four tracks behind them costs more than doing the
  work once.
- **Front-loading stops at the edge of what is specified.** The conversation model and the miniapp
  manifest are deliberately undefined (PRD E2 §6 lists what its API "must not foreclose"), so E1.5 does
  not create their tables. Designing schema for an epic that does not exist buys a migration when the
  epic disagrees. Those tables live in their owning **module**, whose migrations are numbered per
  module — which is why two epics can both add `001` and never collide.
- **E7 stays last.** It needs E2's RBAC *enforcement*, not merely its tables, so no amount of
  front-loading parallelizes it.

### Documentation

- **Contracts describe the post-#42 system, with pending items marked.** E0 must unblock E1–E7, all of
  which land after PR #42.
- **Historical records are superseded in place, never rewritten.** A decision log that edits its own
  past stops being evidence. Corrections are appended with a `Superseded by` line.

---

## 2026-09-17 — `blocked` verdict category, halts to `FAILED` (AG-55)

- **Problem: a deterministic config fault was retried 3× and dead-lettered as an agent failure.** A
  domain observer vetoes a superficially-successful job with `Verdict(retryable=True)` when a business
  result is missing. When the *root cause* is infrastructure — a missing MCP tool credential — the world
  state does not change between attempts, so the full LLM run repeats identically three times (~0.49 USD
  and ~2.5 min of worker per job, guaranteed to fail) before dead-lettering with a message that blames
  the agent. The observer only sees "no business result", not *why*, so `retryable` cannot express this.
- **Fix: a distinct verdict category, not a fourth `retryable` meaning.** `Verdict` gains
  `blocked: bool = False`. It is orthogonal to `retryable` and **overrides** it: `retry_policy.evaluate`
  short-circuits a blocked verdict to `should_retry=False` on the first attempt regardless of
  `retryable` or the error class. Keeping `retryable` a pure "would another identical attempt help?"
  boolean and adding `blocked` for "the deployment is broken" avoids overloading one flag with two axes.
- **A blocked job goes to `FAILED`, not `DEAD` — reusing the dead enum value, not adding one.** `DEAD`
  means "the agent exhausted its retries"; reusing it would keep blaming the agent. The `job.status` enum
  already carries a `FAILED` member that the current consumer never writes (retries go to `TODO`, terminal
  agent failures go to `DEAD`), so rather than add a *new* `BLOCKED` status — and leave `FAILED` as dead
  code — the consumer repurposes `FAILED` as "halted by a blocked verdict" and dispatches
  `job_blocked_after` instead of `job_dead_after`. No migration and no schema change are needed; `DEAD`
  stays reserved for agent exhaustion, so `job:list --status FAILED` isolates config faults from it.
  `app_monitor` grows a `JobBlockedAlertObserver` that emails ops an alert framed as a
  configuration/infrastructure fault — the "alert instead of dead-letter" the report asked for. `FAILED`
  is terminal, so it is excluded from the active-job dedupe set and the dequeue query for free.
  (Reviewer AG-55: prefer reusing the unused `FAILED` value over introducing a parallel `BLOCKED` status.)
- **The framework defines the mechanism; the domain observer opts in.** The observer that knows the veto
  cause is a missing credential (it lives per-deployment in `app/code/`, out of this repo) sets
  `blocked=True`. The framework only honors the contract — no `if provider == …` coupling, no framework
  knowledge of any specific tool.
## 2026-08-25 — D-SSH-1: the SSH private key is never a file; a per-run `ssh-agent` carries it

`workspace:build` used to decrypt `agent_view/identity/ssh_private_key` into
`<build_dir>/.ssh/id_rsa` at mode 0600. **The file mode protected nothing.** Every agent_view runs as
the same uid (`agent`) in the same cron container on the same `/workspace` mount, through a 0755
directory chain — so the key was readable by every other view, and build retention kept a copy for
every retained generation. This was observed in production: one view enumerated another's build
generations, picked a non-truncated `id_rsa`, and used it to push to that view's remote. The GitHub PAT
path had always been done correctly (token decrypted only in the toolbox); the SSH path had not, which
also made the per-view tool gate for git irrelevant.

**What changed.** The build writes **no** SSH files at all; the **non-secret** ones (`id_rsa.pub`,
`config`, `known_hosts`) are written per run into the run HOME. The private key is resolved **per run** and travels config → the spawning process's
memory → the wrapper's environment → an inherited file descriptor → `ssh-add` in a **per-run
`ssh-agent`**. `printf` is a bash builtin, so the key never enters any argv. The wrapper then scrubs it
from the environment with `env -u` and `exec`s the agent command with `SSH_AUTH_SOCK` as its only
secret-bearing capability (the non-secret `GIT_SSH_COMMAND`, `AGENTO_SSH_TTL` and `SSH_AGENT_PID`
remain set; only the key is removed). The key
never becomes a filesystem object — not on the shared mount, not in the container's `/tmp`. Delivery
fails **closed**: if the key cannot be handed over safely the wrapper drops it and warns rather than
writing a file, and if it finds a planted identity in the passwd home it cannot remove, it refuses to
start (exit 78). `workspace:build` prunes legacy keys from its own view's generations (before the
unchanged-checksum early return), and `workspace:ssh-purge` is the one-time repository-wide admin
sweep — deprecated on arrival and scheduled for removal in v0.17 or later, since on this code no run
writes a key file for it to find (ROADMAP.md).

**Why no file, rather than a better-placed file.** Under one uid, no file mode, path choice or delivery
channel can keep one view from another's credential. Each candidate was checked and rejected: a file on
the shared mount (readable while it exists), a file in container-private `/tmp` (same uid, merely
shorter-lived), an environment variable (`/proc/<pid>/environ`), argv (`/proc/<pid>/cmdline`). "No file
at all" is what remained.

**Residual exposure — the complete list, none of it fixed by this change.** All six channels, with
their lifetimes:

1. **The wrapper's own environment block** — `/proc/<pid>/environ`, readable by a same-uid peer during
   the **milliseconds** before `exec env -u …` replaces it. The process substitution that feeds the
   descriptor forks from that shell, so the key is in *its* environ too, for as long as the `printf`
   builtin takes to write and exit.
2. **The inherited key descriptor (fd 3)** — `ssh-agent` does `closefrom(sock + 1)` and `execvp`s the
   inner shell without closing fd 3, so the descriptor survives into that shell and into the forked
   agent process (two handles, one pipe) until `exec 3<&-`. **Tens of milliseconds**, spanning
   `ssh-agent` start plus the `ssh-add` call — a window distinct from (1), since it is after `env -u`
   already scrubbed the environment. It cannot be shortened: `ssh-add` is already the first thing the
   inner shell does.
3. **The live `ssh-agent` socket** — a concurrent peer view can *use* it (sign, and therefore push),
   though never extract the key from it (`ssh-add -L` yields the public half only). Lifetime: **the run,
   plus a tail of ~2 ms under active probing, bounded by 10 s when idle** — in command mode the
   parent `ssh-agent` execs the command and the *child* is the agent, polling for that parent on a
   10-second `parent_alive_interval`; each incoming connection also runs the event loop, so a peer
   that keeps probing the socket triggers the check itself and sees it torn down almost at once.
   `-t` bounds the loaded *identity* independently. Verified live 2026-08-25 (dev deployment): a
   same-uid peer authenticated through the socket (`authenticated via ssh key`), read only the public
   key, and the socket — polled continuously — stopped answering 2 ms after the command exited.
4. **The spawning process's own heap** — the consumer puts the decrypted key in
   `HarnessRunContext.extra_env`, the runner keeps that context and a copy of the env dict across
   `proc.wait()`. Lifetime is **the consumer process's, not the job's**: CPython cannot zeroize a
   `str`, and a freed buffer stays in the allocator's arenas until reuse or process exit. The agent runs
   as the same uid in the same container, so ptrace-class access (`/proc/<pid>/mem`) was not barred by
   file modes either. This is not new to the SSH key — `ctx.credential` already carries provider
   credentials through the identical field.
   **Since 2026-10-09 (WS6)** only the runner server calls it; no agent runs beside the consumer.
   **CLOSED 2026-08-25** by `framework/process_hardening.py`: every framework CLI process calls
   `prctl(PR_SET_DUMPABLE, 0)` at import time, so the kernel reparents its `/proc` entries to root and
   denies ptrace-mode access — and these containers drop `CAP_SYS_PTRACE`, so nothing in the container
   overrides it. Verified live on the dev deployment: as uid `agent`, a read of the consumer's
   `/proc/<pid>/mem` succeeded before and is `Permission denied` after (`/proc/<pid>/environ` likewise,
   now `root:root`). Stated limits: a **40-60 ms measured** window between `execve` (which resets
   dumpable to 1) and the call, and a parent shell that exported the variables still holds them in its
   own heap. This is process hardening — not a boundary between agent_views.
5. **The `agento run` transport chain — BOTH its headless and interactive forms.** The key is
   resolved **inside cron**, by `modules/agent_view/.../prepare_run.py` (`resolve_ssh_identity`), and
   returned to the host CLI as part of the `prepare-run` **JSON payload over a `docker exec` pipe** —
   never a file, never echoed back, and stdout is suppressed on a parse failure so the `env` field
   cannot leak through an error message. The host CLI then holds that value and passes it back into
   the sandbox with a **name-only** `-e KEY`, so the VALUE is read from an environment the host
   already holds. **The two forms expose it in different places, and the difference is the whole
   point of naming them separately:**
   - *headless* (`cli/run.py:143`) builds a **Python dict** (`child_env`) and hands it to
     `subprocess.run` as the `docker` client's environment. The host CLI's own `os.environ` is
     **not** touched, so `/proc/<the-CLI-pid>/environ` never carries the key; the exposure is the
     CLI's **heap** plus `/proc/<the-docker-client-pid>/environ` for the life of that child.
   - *interactive* (`cli/run.py:187`) calls `os.environ.update(...)` before `execvp`, because an
     exec'd process inherits only its own environment. That one **does** put the key in
     `/proc/<pid>/environ` of the host CLI process, which then becomes the `docker` client.

   Either way it is never a file, never echoed back, and stdout is suppressed on a parse failure so
   the `env` field cannot leak through an error message. Same trust boundary this channel already
   carries provider API keys across.
6. **The credential store itself, to any process running as the container's one uid.**
   **CLOSED 2026-09-23.** The cron container holds the database credentials and
   `AGENTO_ENCRYPTION_KEY`, and its entrypoint used to write them to a mode-0644 file
   (`/opt/cron-agent/env`) because `su - agent` wiped the environment for the crontab and the
   consumer. Every agent_view's run is the same uid, so any agent could source that file and
   decrypt **any** view's key — with `bin/agento agent_view:prepare-run <peer-view>`, which
   prints the resolved key in its JSON `env` field, or with a database client directly.

   **Superseded 2026-10-09 (WS6):** agents now run in the runner, so the V0 delivery below is
   removed; see the 2026-10-09 entry at the top.

   The mechanism that closes it (**V0**, owner decision 2026-09-23): the container keeps **one**
   uid and one shared `/workspace` — views seeing each other's files is a wanted property, so
   **Option B / AG-42 is cancelled, not deferred** — and the *store* is taken away from that uid
   instead.
   - `/opt/cron-agent` is `root:root`; nothing under it is agent-writable.
   - The entrypoint splits the environment by `credential_store_env.is_credential_store_name`:
     the store shapes go to `/opt/cron-agent/env` (`root:root 0600`), everything else to
     `/opt/cron-agent/env.public`. Both files are NUL-delimited, so a value containing a
     newline cannot forge a second assignment.
   - `su - agent -c …` is replaced by `/opt/cron-agent/launch.sh` (`root:root 0700`), which
     re-execs through `env -i`, imports `env.public` **without evaluating it**, and drops
     privilege with `setpriv --reuid agent`. `setpriv` preserves the environment — which is
     exactly why the launcher builds that environment from empty.
   - The store never crosses an `execve`: `launch.sh --store` stays root and runs
     `/opt/cron-agent/drop.py`, which reads the file, drops every id to `agent` in-process,
     calls `prctl(PR_SET_DUMPABLE, 0)` and only then loads the payload into
     `framework/store_env.py`'s private mapping and imports the CLI. An exec resets dumpable,
     and the images carry no yama `ptrace_scope`, so a store handed across one would be
     readable to a same-uid `PTRACE_ATTACH` for the whole of Python's startup. It never enters
     `os.environ` either, so no child inherits it.
   - The managed crontab belongs to **root**, rendered every minute by
     `/opt/cron-agent/install-crontab.py` from the *installed* module catalog and the `schedule`
     table — two inputs uid `agent` cannot write. `app/etc/modules.json` is deliberately not
     read by root; enablement is enforced after the drop by the `cron:run` dispatcher.
   - Every `docker compose exec` into the `cron` service enters as root and goes through the
     launcher, so an operator-initiated command has no store in its initial environ either.

   Residual after V0: root itself. See
   [docs/architecture/cron-privileges.md](docs/architecture/cron-privileges.md).

Four of the six are gone within seconds of the run ending; (4) is closed outright as of 2026-08-25,
and (6) as of 2026-09-23.
**No channel is a file holding the key** — that is what this change buys, and the lifetimes above are
what it does not. Channel (6) involved a file, the cron env file, which held not the key but the
means to decrypt it; it predated this change, was not part of the waiver, and is closed. A future change that adds a channel adds it here and to the plan's AC4-residual list; the two
counts must match.

**Options considered.**

- **Option A (chosen)** — no file; per-run `ssh-agent`. Contained: no container or permission-model
  change. Removes the capability the incident actually used.
- **Option B** — a distinct OS uid per agent_view (per-view user created in the entrypoints, jobs
  spawned via `setpriv`/`gosu`, run HOME and socket dir 0700). Closes channels 1–4 and 6, and also stops peer
  views reading each other's *artifacts* — the same production job grepped a peer's tree for `ghp_` /
  `github_pat_` tokens, which Option A does not address. Cost: the container entrypoints, file
  ownership across `/workspace`, the artifacts cleanup paths, and every existing deployment's on-disk
  ownership.
- **Option C** — proxy git-over-SSH through the toolbox, so the agent holds neither key nor socket; the
  model the GitHub PAT path already follows, and the only option that fully satisfies
  `RULES.md:112` (now `RULES.md` SEC-1). Cost: largest — a new toolbox git surface, and it changes how every agent does git.

**Waiver (granted 2026-08-23 by the project owner, recorded 2026-08-25).**
`.claude/skills/agento-code-review/RULES.md:112` (now `RULES.md` SEC-1) — "Agent code must never hold, read, or pass
credentials" — is **explicitly waived for this one credential, at Option A scope**, on these terms: it
covers only the SSH private key used for git, delivered exactly as described above; no other credential
and no other delivery channel; and the waiver stands until Option C (a toolbox git proxy) replaces it.
**Option B is cancelled** (2026-09-23): agent_views share one uid and one `/workspace` by
design, and residual channel (6) — the reason Option B was tracked — is closed by V0 above
([ROADMAP.md](ROADMAP.md)).

**What this is not.** Option A is a large, real reduction in exposure. It is **not** an authorization
boundary, and nothing in the code, the docs or a commit message may describe it as isolation between
agent_views. Under one uid, that boundary does not exist; Option B is what would create it.

---

## 2026-09-12 — VersionedArtifacts: the `artifacts` container ships unconditionally, and a disabled module answers 503

- **Decision:** the serving container is written into every rendered `docker-compose.yml` with no
  per-module condition, and `app/etc/modules.json` is bind-mounted read-only so the server itself
  refuses to serve when `versioned_artifacts` is disabled.
- **Why unconditional:** `regenerate_compose` has no per-module service mechanism — `render_compose`
  (`framework/cli/_provisioning.py`) is placeholder substitution, and "modules declare compose services"
  is a framework feature this ticket is not buying. The precedent is the existing unconditional
  `storage/versioned-artifacts` bind mount on the toolbox.
- **Why the gate exists anyway:** without it, `mo:di versioned_artifacts` removes the tools and leaves
  every previously published version still answering on loopback, which breaks CLAUDE.md's "every module
  must be safely disableable". An earlier wording of this deviation claimed a disabled deployment serves
  "an empty tree" — that is only true before anything is published.
- **The gate mirrors module enablement, not the `is_enabled` tool gate.** Absent file, absent key or
  unparseable file all mean SERVE, because `app/etc/modules.json` lists only explicitly toggled modules,
  so absence is "enabled". The `is_enabled` gate is the one that fails closed; do not conflate them.
- **Severity, stated honestly:** the port is loopback-only, so the content was reachable only by someone
  who already has a shell on the host and could read the published tree directly. The gate buys correct
  disablement semantics and an operator expectation that holds, not a new privilege boundary.
- **No `networks:`, no `env_file:`, no `environment:` — deliberate, and a comment above the service says
  so in both compose files.** One `networks:` line added for consistency puts every artifact on
  `agento-net`, where every agent in every agent_view can read every artifact over plain HTTP with
  `allowed_artifacts` bypassed for reads, silently and with no audit row.

## 2026-09-12 — VersionedArtifacts: the serving container is `node:http`, not Express

- **Decision:** `server/artifacts-server.js` uses `node:http` plus a small extension→MIME map instead of
  `express.static`, although `express` is already a toolbox dependency.
- **Why:** `express` does not resolve under vitest — vite maps the bare specifier to a phantom path at
  the vitest root and the package's own `require('./lib/express')` then fails (`Cannot find module
  './lib/express'`). An Express version of this file could carry no test at all, and the plan's test
  list — symlink refused, dotfile refused, 503 gate, `EINVAL` retry — *is* the security story.
- **Alternative rejected — a test-only `resolve.alias` in a new `vitest.config.js`.** It works
  (measured), but it changes module resolution for the whole suite to paper over one quirk, and it would
  leave the tested path different from the production path.
- **What Express would have bought is small:** the containment check is ours either way — `send` does
  zero `lstat`/`realpath` and served a file through a symlink pointing outside the root. What is
  genuinely absent is `Range`, `ETag` and conditional requests; acceptable for an artifact preview, and
  recorded here rather than discovered later.
- **Consequence:** the server has no npm dependency at all, so `/app/modules/core` is a consistency
  choice, not a module-resolution requirement.

## 2026-09-06 — VersionedArtifacts: Git as the storage engine, invoked only from the toolbox

- **Decision:** back versioned artifacts with the real `git` binary, added to the toolbox image, over a
  dedicated `storage/versioned-artifacts` volume.
- **Alternative rejected — `isomorphic-git`.** It has no linked-worktree API, and a draft in PRD §6 *is*
  a linked worktree: several editable checkouts of one repository, isolated from each other. Emulating
  that with copies would lose the atomic ref operations the whole design rests on.
- **Why it is safe:** the agent never receives a generic `git(command)` for this store (PRD §32), and the
  store is not mounted in its container at all. Every invocation is built by the module with fixed
  `-c core.hooksPath=/dev/null -c core.symlinks=false` flags and a scrubbed environment (no `HOME`, no
  global/system config, no credential helper, `GIT_ALLOW_PROTOCOL=none`), so repository content can
  never execute and no remote can ever be reached.

## 2026-09-06 — VersionedArtifacts: the store is toolbox-only

- **Decision:** mount `storage/versioned-artifacts` into the toolbox and nowhere else — not cron, not the
  sandbox.
- **Why:** the toolbox is the only container with secrets and the only one that validates requests. A
  mount in the sandbox would let the agent read and write versioned content directly, bypassing the
  `is_enabled` gate, the per-`agent_view` artifact allowlist, the size limits, the locking and the audit
  trail in one step.

## 2026-09-13 — VersionedArtifacts: the agent owns the whole lifecycle, scoped by a derived namespace

- **Supersedes** the creation half of the 2026-09-06 entry below: creation is no longer withheld from
  the agent. Artifacts are a collaboration mechanism between agents, and a lifecycle that needs an
  operator to bootstrap or finalize it is not one — an agent must be able to init, iterate, hand the
  code to a sub-agent, and publish, unattended.
- **Decision:** `versioned_artifact_init` is a tool, gated on its own `is_enabled` key like every
  other. An agent may create `av<agent_view_id>-*` — DERIVED from the session, never configured and
  never stored — plus anything `allowed_artifacts` grants it, capped by `limits/max_agent_artifacts`.
- **Why an `owner` marker beside the artifact and not the `owner` column.** The column decorates the
  store (a failed INSERT keeps the artifact), so it cannot carry authorization. The marker is written
  inside `init`'s own compensating `try`, so a half-written one takes the artifact with it, and an
  artifact with no marker is reachable only through `allowed_artifacts` — which is what makes the
  change need no migration. This replaced an `av<id>-` code PREFIX: the prefix carried ownership in
  the NAME, so the agent had to know and type it and every artifact wore an operator concern in its
  URL.
- **Why the cap counts `filter(mayUse)` and not the store.** A store-wide count answers "how many
  artifacts does every other agent_view hold" in at most `cap` calls, and — with delete reachable only
  by an operator — lets one view lock creation out for all of them until a human intervenes. One word of filtering removes both.
- **Alternative rejected — a `publish/agent_owned` switch.** `save_version` already materializes every
  saved version into the served tree; `publish` only moves `current`. A switch there would guard an
  open wall, block the loop this entry exists to enable, and be a second allow-list beside
  `is_enabled`, which CLAUDE.md forbids. The operator's opt-in is the `is_enabled` pair.
- **Known limit, deliberate:** `agent_view_id` is asserted by the caller (`?agent_view_id=` on the SSE
  URL), so the namespace SCOPES cooperating views rather than authorizing them. (Closed by AG-16: the
  view now comes from the session's capability row.) The fix is
  session-bound identity in the framework, not a module-local check — see ROADMAP.md.
- **Cost, accepted:** *Amended 2026-10-11 by D-MINIAPP-2: delete moved to the panel (leaf
  `admin.artifacts.delete`, renamed `versioned_artifacts.delete` by D-ADMIN-ACL-2); it is still not a tool.* `artifact:delete` is the operator's alone — destroying an immutable history is
  not something a self-asserted identity may do — so for an agent the cap is still a one-way ratchet
  and a human is what resets it.

## 2026-09-06 — VersionedArtifacts: artifact creation is a host command, not an HTTP route

*Amended 2026-10-11 by D-MINIAPP-2: superseded. `artifact:init`, its Node CLI and
`_LOCAL_MODULE_COMMANDS` are removed; only an agent creates an artifact (O-3).*

- **Decision:** `artifact:init` runs on the host and pipes a payload into
  `docker compose exec -T toolbox node …/cli.js`. It stays the operator's equivalent of the tool —
  it is the only path that can import a host directory as version 1.
- **Alternative rejected — an Express route on the toolbox.** The toolbox authenticates no caller, so
  every route it serves is reachable by the agent. A route would have meant handing the toolbox an
  arbitrary host path to read — which is also why the TOOL takes no `--source` (see the entry above).
- **Consequence:** the command must not be proxied into cron (which sees neither the host source nor the
  storage volume), but it is still a *module* command, so it lives in `_LOCAL_MODULE_COMMANDS` — that
  stops the proxy while leaving the module bootstrap that registers it with argparse intact.

## 2026-09-06 — VersionedArtifacts: no runtime stale-lock breaking

- **Decision:** a held lock is simply held. Abandoned locks are cleared by a sweep at toolbox startup,
  never by a waiter.
- **Why:** `mkdir` gives atomic *acquire*, not atomic *break*. Breaking is a read-then-delete pair, and a
  third process can acquire in the window between them — so a waiter that deletes an aged lock can
  destroy a lock someone else is actively holding. An ownership token makes *release* safe; it cannot
  make breaking safe.
- **Cost, accepted:** an abandoned lock returns `DRAFT_LOCKED` until the next toolbox start. A stuck
  draft is recoverable by an administrator; two interleaved mutations on one worktree are silent
  corruption. If this bites in practice the fix is a kernel-backed lock, not a shorter stale timeout.

## 2026-09-06 — VersionedArtifacts: one toolbox instance per `storage_root`

- **Decision:** a given store may be used by exactly one toolbox instance. Recorded in `system.json`
  field help, the developer doc, and here.
- **Why:** acquire is safe across processes, but the startup sweep is a check-then-delete pair with no
  concurrent acquirer *by assumption*. A second toolbox on the same volume can take a lock inside that
  window and have it deleted underneath a live mutation.
- **Alternative rejected — a longer stale timeout.** It narrows the window and looks like a fix; it does
  not close it. Supporting multiple instances needs a real distributed lock, which PRD §28 explicitly
  scopes out ("one storage/VPS").

## 2026-09-06 — VersionedArtifacts: a version carries no description

- **Decision:** `versioned_artifact_list_versions` returns `{version_id, revision}` only. The label passed
  to `save_version` is persisted in `versioned_artifact_audit.description`.
- **Superseded 2026-09-12:** the tool now returns `{version_id, revision, preview_path}` — a third field
  that says where the version is served, not a label. The decision above still stands for the *label*:
  no version carries a description of its own.
- **Why:** a version is a ref pointing at a commit and cannot hold a message of its own. Returning the
  draft's last change message under the name `description` would hand the caller a field that looks like
  the label they supplied and is not — the worse of the two failure modes. Inventing a field the PRD
  does not define is the other.
- **Forward path:** an annotated tag object per version, whose subject is a real version label.

## 2026-08-23 — Toolbox east-west auth: a DB-backed capability, not a shared secret or a network boundary

Closes the caller-authentication half of the N5-2 internal-caller gap for all four channels at once
(the co-tenant half — concurrent runs sharing the `agent` UID — stays OPEN) (`jira`, `outlook`, `bitbucket`,
`github`). Reference: [docs/architecture/zero-trust.md](docs/architecture/zero-trust.md),
[docs/cli/capability.md](docs/cli/capability.md).

- **The claims move server-side.** `/mcp`, `/sse` and every `/api` route now require a capability token.
  The toolbox looks the token's SHA-256 hash up in `toolbox_capability` and takes `agent_view_id` and
  `job_id` from **that row**. A query string or a request body may still carry an `agent_view_id`, but it
  is only ever *compared* with the capability's scope — a mismatch is refused, never honoured. A caller
  therefore cannot select a scope it was not issued.
- **Why a DB capability and not a shared HMAC secret.** A signing key placed in the cron container would
  sit next to a shell-capable agent, so it is exfiltratable; and one key mints *every* scope, so a single
  leak grants the whole deployment. A capability is a random opaque string that only the DB can
  interpret, is minted per run for one view (and one job), expires, and can be revoked at any moment.
  Nothing reusable ever reaches the agent-adjacent container — which is also why this needs **no new
  `AGENTO_*` cron env var** (see [docs/architecture/cron-env-contract.md](docs/architecture/cron-env-contract.md)).
- **Why network segmentation alone was rejected.** Marking `agento-net` internal and exposing only MCP to
  the sandbox stops an *outsider*, not the agent. The agent must legitimately reach the MCP port, and over
  that same port it could open a session naming another view. Segmentation cannot authorize; it can only
  reduce who may ask. It stays a useful defence in depth, not the fix.
- **Three kinds, least privilege each.** `mcp_job` (a consumer-run job — never mintable by hand, revoked
  on the job's terminal transition), `mcp_interactive` (one `agento run` session, 12 h), `internal_rest`
  (Python publishers and channels, 120 s). Scoped `/health` diagnostics accept `internal_rest` only: an
  MCP kind lives inside the sandbox, and a diagnostic that reports backend reachability would be an
  infrastructure oracle for the agent.
- **`/mcp` and `/sse` revoke differently, deliberately.** Streamable HTTP re-verifies on every request, so
  a revocation is immediate. SSE verifies at connect, so a revocation lands at the next connect. Both are
  documented rather than papered over; job capabilities are additionally bound to the job's lifetime.
- **`/config-test` (added in v0.17) joins the guarded set, with a viewless exception.** A config test at
  the default scope has no view to mint against, so `toolbox_capability.agent_view_id` is nullable for
  an `internal_rest` row without a job — and only `/config-test` opts in (`allowViewless`). Every other
  guard still refuses a viewless row, because the lenient loaders read global config for a missing
  view. `run_id` (the interactive-run desk) stays a query parameter: it names a directory, not a scope.
- **The token is a credential.** It goes to stdout once, travels onward only by stdin or a mode-0600
  file, is replaced with `cap=***` in any agent output the framework persists, and is never written to
  argv, a log, or shell history.

---

## 2026-08-18 — Job dedupe by SELECT-then-INSERT, not `INSERT IGNORE` (AG-22)

- **`INSERT IGNORE` burns an auto_increment id on every rejected duplicate.** MySQL/InnoDB allocates the
  next `job.id` *before* the unique-key check on `idempotency_key`, so a duplicate publish that inserts
  nothing still advances the counter. High-churn sources (an idempotency key that rotates on every remote
  poll) therefore drove `job.id` up unbounded even though no row was written. The dedupe worked; the id
  space leaked.
- **Fix: `SELECT id ... WHERE idempotency_key = ?` first, then a plain `INSERT` only when absent.** No
  probe row is inserted, so the counter stays flat for duplicates. Applied in both publish paths —
  `framework/publisher.py` (Python) and `modules/core/toolbox/schedule.js` (the `schedule_followup`
  tool). The `uq_jobs_idempotency` unique key is kept as the source of truth.
- **The unique key still guards the race.** SELECT-then-INSERT is not atomic: two publishers can both
  pass the SELECT. Both paths catch the resulting duplicate-key error and report a duplicate, never an
  error — the Python path on `pymysql.err.IntegrityError` (rolls back, returns `False`); the JS path on
  `ER_DUP_ENTRY` (errno 1062), returning the same "duplicate prevented" message as a SELECT hit.
  Correctness still rests on the unique constraint; the SELECT only spares the common case its wasted id.

---

## 2026-08-14 — GitHub PR-review channel (`src/agento/modules/github/`)

A port of the Bitbucket channel to GitHub: same two lanes, same zero-trust token boundary, no framework
changes, no schema migrations. Details: [docs/modules/github.md](docs/modules/github.md).

- **Standalone module, no shared "forge" abstraction with `bitbucket`.** The two providers' comment,
  review and resolution models diverge materially (three comment surfaces vs one; GraphQL-only thread
  resolution; an append-only review history instead of an event log; no server-side author filter), so a
  common base class would be an abstraction over the parts that differ. Per CLAUDE.md principle 1, three
  similar lines beat a premature abstraction. `bitbucket` is not touched.
- **Bearer auth, no email.** GitHub authenticates with `Authorization: Bearer <PAT>`; unlike Bitbucket's
  Basic `base64(email:token)` there is no account email in the auth path at all.
- **A failed call reports GitHub's `message`, not the bare status** (2026-08-15, reversing this module's
  original drain-and-discard). The first live run proved the cost of hiding it: `github_create_pr` was
  refused because the PAT could not write, the agent was told only `create failed: HTTP 404`, and it
  concluded — reasonably and wrongly — that the repo was off the allow-list, because "no such repo",
  "your token may read but not write" and "the org has not approved this token" are the SAME 404 with
  different messages. The boundary is unchanged, only narrowed to what it was protecting: `describeHttpError`
  reads `message` + up to three `errors[]` `resource/field/code` triples and NOTHING else (a non-JSON
  body is an error page — a rate-limit or proxy HTML — and is dropped), caps the text at 300 chars, and
  redacts the configured token from it first, so relaying the provider's words cannot re-open the
  credential boundary that drain-and-discard held structurally. Redaction ignores secrets under 8 chars:
  a one-character "token" is a substring of ordinary words, and rewriting them destroys the diagnostic.
  `bitbucket` keeps the old behaviour — the same change there would alter a shipped channel's error
  contract and belongs to its own change, not to this port.
- **The `repo` ARGUMENT is normalized; the `repo_allowlist` is not** (2026-08-15, reversing "both
  spellings are DIAGNOSED, never accepted" — GitHub *and* Bitbucket, on the same live-run evidence). The
  refusal was one half of the same incident: the agent wrote `repo: "openagento/agento"`, was told only
  that it was "not allowed", rewrote it, and read the resulting 404 as proof that the allow-list was
  wrong. Two changes, both on the tool side. (1) The format rule now lives in the **argument's own
  schema description** ("Bare repository name WITHOUT the owner prefix, e.g. `agento` not
  `openagento/agento`"), because `github_create_pr`'s prose already said "the owner is fixed by
  configuration" and that is a sentence about policy, not about format — a model that has used `gh`
  writes `owner/repo` regardless. (2) A prefix that **equals** the configured owner/workspace is
  stripped and the call proceeds; any other prefix is refused *by name* (`the owner is fixed to "acme"`).
  This widens nothing: the request URL is built from the configured owner either way, so normalizing the
  argument cannot redirect a call, and what remains after the strip must still be an **exact** allow-list
  entry — normalizing *config* entries is the widening that stays forbidden, and an owner-prefixed
  `repo_allowlist` is still only diagnosed in the error text. Bitbucket's `source_repository` is
  untouched: `workspace/repo` is its documented form, not a mistake to absorb.
- **Client-side author filter, `poll_top` applied after it.** `GET /repos/{o}/{r}/pulls` has no author
  filter, so agent-authored PRs are selected in the toolbox and the cap counts *matching* PRs. Capping
  before the filter would let a repo full of third-party PRs silently starve the agent's own.
- **Three comment surfaces merged into one ordering** (issue comments, inline review comments, review
  bodies). The watermark is therefore cross-surface: an agent reply on any surface silences the others.
- **The watermark comparison is `>=`, not `>`.** GitHub timestamps are second-precision and nothing
  orders a comment against a commit (or against a reply on another surface) inside one second, so a tie
  cannot be broken — only given a direction. `>=` costs at most one unnecessary job, when the real order
  was "feedback, then answer" and nothing had been published yet; later scans dedupe on the unchanged
  idempotency key. `>` instead loses a real "answer, then follow-up" permanently and silently. Bitbucket
  keeps `>` because its `created_on` carries microsecond precision, where the tie is not the ordinary
  case.
- **Thread resolution is GraphQL-only, and its failure means "unknown", not "unresolved".** REST exposes
  neither thread ids nor resolved state. If the GraphQL call fails or its 100-thread/100-comment bound is
  hit, that PR's comments lane is skipped for the poll. Degrading to "unresolved" would re-raise feedback
  the agent already resolved, every poll, forever.
- **`github_set_review` has no `none`.** GitHub cannot retract your own review; the API takes
  `APPROVE | REQUEST_CHANGES | COMMENT`. `comment` was added in place of the dropped `none`.
- **Rate limits: 403 *or* 429, and never retry earlier than instructed.** A 403 counts as a rate limit
  only when it carries `retry-after` or `x-ratelimit-remaining: 0`. If the instructed wait exceeds the
  15s cap the toolbox gives up the poll rather than shortening the wait — the cap exists because a hold
  longer than the publisher's 60s HTTP timeout buys nothing, and an integration test asserts the two
  numbers stay compatible across the language boundary.
- **The changes lane uses each reviewer's current position, not "any CHANGES_REQUESTED ever".**
  `GET /pulls/{n}/reviews` is a full history that keeps a superseded review forever, so the history is
  folded per reviewer (ignoring `COMMENTED`/`PENDING`) and only reviewers currently at
  `CHANGES_REQUESTED` count. Otherwise an approved PR would be re-queued indefinitely.
- **Entries without a login are dropped at the toolbox.** GitHub returns `user: null` for deleted/ghost
  accounts; such a comment must never become a `RequesterTrust.ACCOUNT` requester key.
- **Truncation blocks publishing, it does not just get logged.** Every bounded scan records itself on the
  PR record, and the publisher skips a lane whose decision depends on a truncated scan. The force-push
  watermark reads the PR's **head commit** directly instead of paging its commit list — one request that
  is always correct — and an absent/unfetchable/undated head commit is itself a truncation.
- **The API host is fixed (`api.github.com`); GitHub Enterprise Server is out of scope.** A
  caller-supplied API base on `/verify` would turn the toolbox — the only container holding secrets,
  reachable from the agent's Docker network — into an SSRF probe against internal hosts.
- **Scope enforcement is declarative, not prose.** `github_token`, `github_login` and `repo_allowlist`
  set `showInDefault: false` / `showInWorkspace: false`, so `config:set` refuses them outside agent_view
  scope (`framework/config_schema.py:is_scope_allowed`). The token therefore cannot reach DEFAULT, where
  `bootstrap()` would decrypt it in the cron process. The remaining three paths are deliberately
  unrestricted: `github_owner` may legitimately be deployment-wide, and `enabled`/`poll_top` are
  operational switches.
- **Two-sided ENV guard.** `showIn*` binds the DB write path only; `CONFIG__GITHUB__*` still outranks the
  DB in `resolve_field`. `src/env_guard.py` and `toolbox/env-guard.js` therefore refuse the same three
  keys on all four surfaces (publisher, REST handlers, MCP registration, onboarding completeness), and an
  integration test asserts the two key lists cannot drift apart. A one-sided guard would be worthless:
  the toolbox's own `config-loader.js` accepts the same override.

**Two framework follow-ups this port deliberately did not make** (actionable by someone else):

- **No per-field `toolbox_only` in the config resolver.** A field only the toolbox should ever resolve is
  still resolved by `bootstrap()` from ENV (`framework/config_resolver.py:209`) for every enabled module,
  before any module code — including this module's guard — can run; the only remedy available to a module
  is to refuse to operate. **Owner sign-off 2026-08-13:** this port ships with that residual accepted,
  because it is a misconfiguration path, not a deployment one — credentials are stored encrypted in
  `core_config_data` at AGENT_VIEW scope (as `bitbucket` and `outlook` do), `load_db_overrides` reads
  DEFAULT only, and nothing in this module asks for a `CONFIG__*` credential override. Setting one is the
  same act that would leak `jira`'s, `outlook`'s or `bitbucket`'s credential today with no guard at all;
  `github` is the only one of the four that detects it and refuses. See ROADMAP.
- **N5-2, internal-caller auth — CLOSED 2026-08-23.** This port shipped at parity with the residual
  accepted (owner sign-off 2026-08-13). The framework fix landed later and applies to all four modules
  at once: every MCP session and every `/api` route needs a capability token, and `agent_view_id` comes
  from the capability row rather than from a query string or a body. See the 2026-08-23 entry above.

---

## 2026-08-04 — Refresh lease + quarantine provenance: one job at a time may rotate a single-use credential

- **The bug.** On a 10-worker deployment (`AGENTO_CONSUMER_MAX_WORKERS=10`) the Claude OAuth
  row `id=1` was auto-quarantined with `401 Invalid authentication credentials` four times
  inside log retention, until both OAuth rows were `status='error'` and **all** production
  traffic silently ran on the paid `anthropic_api_key` — a spend-cap risk, not a cosmetic
  one. `select_credential` commits inside itself, so its `FOR UPDATE` row lock dies the moment
  selection returns: ten workers were handed the same row, each materialized the same
  single-use refresh token, and the first job to rotate it invalidated the copy the other
  nine were about to replay. Per-run HOME isolation (2026-05) isolates *files*; it never
  isolated the shared rotating *credential*.
- **The 401 moved from `AUTH_ERROR_PHRASES` to the existing `TransientAuthError` rule — a
  one-line deletion, not a new mechanism.** `_classify_error` is ordered: rule 1 (known
  permanent phrases) is checked before rule 3 (`_is_transient_credential_rejection` =
  credential word + `\b401\b`). Rule 3 already matched the incident's message; listing the
  phrase in rule 1 **shadowed** it and poisoned a healthy subscription instead. Removing the
  phrase routes it onto the throttle path that already existed — `throttled_until`,
  `status='ok'`, `retry_with_other_token`, `credential_auth_throttled_after` — whose docstring
  already named this cause ("usually a stale access-token copy from a concurrent refresh").
  A replayed single-use secret is transient by construction.
- **The credential-aware half of that decision lives in the consumer, because the parser cannot
  make it.** A parser sees only a message, so a genuinely dead **non-rotating** credential (a
  revoked API key) emitting the same phrase would now be throttled forever — trading one
  silent failure for another. `_handle_transient_auth` therefore branches on the
  framework-owned flat `refresh_token` field (never a provider-specific `type == 'oauth'`
  literal, principle #6): rotatable ⇒ throttle; nothing to rotate ⇒ delegate to
  `_handle_auth_failure` so it still reaches the visible fail-closed state. The three
  remaining phrases keep their one-strike poison semantics: a dead licence must surface.
- **A refresh lease makes a near-expiry rotating credential exclusive for the duration of one
  run.** `select_credential` excludes rows under a live lease for **every** caller, and takes
  the lease in the SAME statement that stamps `used_at` (so the returned `CredentialRecord`
  truthfully carries it, and the statement count stays 3). Only a credential judged
  *refresh-imminent* is made exclusive — a fresh credential is still shared by all ten workers,
  so the fix does not serialize the pool. Freshness comes from `credential_ttl_seconds(credential)`
  on the harness's `WorkspaceAdapter` (claude: `expiresAt` from the encrypted payload; codex:
  the `exp` claim of its own access-token JWT). It is **declared on the protocol**, not
  `getattr`-probed, for the same reason `capture_refreshed_credentials` was (D13 below): a
  silently-missing hook is a silently-skipped freshness check. That is safe because `bootstrap`
  isinstance-gates the `AgentHarnessAdapter` only, and `runtime_checkable` `isinstance` is a
  presence check over that class's own attributes — it never recurses into `workspace_adapter`,
  so adding a member here cannot unregister a harness.
- **`leased_until` is a renewed LIVENESS deadline, not a duration estimate.** Nothing bounds a
  job's wall clock — `job_timeout_seconds` bounds each CLI *subprocess*, and stale-job
  recovery skips any live pid (a real 27-minute run succeeded) — so a clock-derived TTL would
  break exactly the long runs it was meant to protect. Instead the consumer renews the leases
  it holds from its own main-loop tick **and** from an uncapped shutdown drain (today's
  `executor.shutdown(wait=True)` is itself uncapped; a cap would re-break the lease for the
  jobs that outlive it). A lease therefore lives exactly as long as this process has a worker
  for that job — covering the pre-pid setup window and the post-exit capture window — and a
  dead consumer's leases expire within one TTL with **no reaper**. Renewal is deliberately not
  driven from `_recover_stale_jobs`: that runs once at startup and is pid-based, and
  `os.kill(pid, 0)` is false between subprocess exit and credential capture, so a pid-driven
  reaper could free a lease mid-rotation.
- **The lease stops reselection, not credential writes — so `register_credential` refuses to
  write through a live one** (`CredentialLeasedError`, surfaced by `credential:register` /
  `credential:refresh` after a rollback). Otherwise an operator's fresh credential would be
  overwritten minutes later by the leased job's own capture, which rotates from the chain it
  materialized *before* the refresh. The expiry comparison is done in SQL
  (`leased_until > UTC_TIMESTAMP()`), like every other lease comparison, so a skewed host clock
  can neither refuse a dead lease nor write through a live one. No CAS on the credential write:
  the two colliding writers are excluded structurally instead, and a CAS miss would *discard*
  the only live refresh token.
- **`error_source ENUM('auto','operator')` lets the framework clear only its own
  quarantines.** The 2026-06-15 rule — a rotation must not resurrect an operator's decision —
  still holds; an *automatic* quarantine simply is not operator state. So a successful run
  (not a rotation: a run can rotate and still 401) clears `error_source='auto'` and nothing
  else. `mark_credential_error`'s default is `'operator'`, fail-closed, so a caller that forgets
  to say `source="auto"` gets the stickier state. NULL provenance — every row quarantined before
  migration `034`, including production `id=1` — is treated as operator/unknown and never
  auto-cleared: the migration resurrects nothing, at the cost of one explicit `credential:reset`.
- **No new env var.** The freshness horizon derives from `job_timeout_seconds` (+900s slack);
  the entrypoint whitelist only forwards `AGENTO_*` knobs and an AST test guards every
  `from_env()` literal against it, so a derivable knob is pure maintenance cost.
- **Honest scope.** Replay is not made *impossible*: the horizon is a heuristic, so a run
  handed a credential judged fresh can still cross expiry mid-run. That residual path is why
  the reclassification matters — the consequence is a self-expiring throttle plus fail-over
  rather than a quarantine — and it is measured by the `rotated WITHOUT holding a refresh
  lease` ERROR log, which must stay empty in production. Closing it outright needs mid-run
  capture, or withholding the refresh token from non-holders; both are follow-ups. A proactive
  warm-up refresh (which would make the exclusive window nearly invisible) is gated behind a
  live-CLI experiment and is not part of this change.
- **Changed 2026-10-08 (AG-65):** the lease no longer lasts for the whole run. The consumer
  refreshes the leased credential out of band and releases it before the job starts. See
  "AG-65 refresh outside the job" above.

---

## 2026-08-04 — One closed `AgentProvider` enum split into harness / provider / model

The refactor that made the "framework is agent-agnostic" rule (AGENTS.md #6, now RULES.md PLC-2) actually
true. Full contract: [docs/architecture/harness-contract.md](docs/architecture/harness-contract.md).

- **D1 — Three axes, not one.** `AgentProvider(CLAUDE|CODEX)` keyed **five** registries
  (runners, config writers, CLI invokers, auth strategies, transcript readers), so one enum
  value had to mean three unrelated things: the driving *program*, the model *vendor*, and
  implicitly the credential pool. Adding a third agent meant editing the enum — i.e.
  editing the framework, which the rule forbids. Split into **harness** (program) /
  **provider** (model-API vendor) / **model**. The axes are genuinely independent: one
  harness can offer several providers, only some of which need a credential.
- **D2 — One open registry replaces five enum-keyed maps.** `register_harness(descriptor,
  adapter, module, runtime_config_fields, config_schema)` from a single `agent_harnesses`
  entry in the module's `di.json`; one loader (`bootstrap._load_agent_harnesses`) replaces
  five. The last three arguments are positional and required: a default would let a missed
  call site register a silently broken config channel (an empty namespace resolves nothing,
  an empty allow-list disables it) that bypasses declaration validation altogether.
- **D2b — A command is argv *plus* stdin.** `CommandBuilder.stdin_payload` was added
  because a CLI may accept its prompt only on stdin: Pi's `-p` refuses a value starting
  with `-` (`dist/cli/args.js:109-116`) and Agento prompts come from Jira titles and mail
  subjects. It belongs to the builder, not the runner, because there are **two** spawn
  paths (the consumer's `SubprocessRunner` and `agento run` via `prepare_run.py`) and one
  definition of the invocation. `input=None` does NOT mean `DEVNULL` — it inherits the
  caller's stdin — so the no-payload branch keeps `stdin=DEVNULL` explicitly, and
  `input=<str>` requires `text=True` or it raises before the agent is spawned.
- **D2g — Raw MCP JSON Schema is used as Pi's tool parameter schema, unconverted.**
  Spike S1 against the live API: a `tools/list` `inputSchema` containing a nested object, a
  string `enum` and an optional field works directly as `ToolDefinition.parameters`, and the
  model calls the tool with correctly typed arguments. So there is no `Type.Object`
  conversion layer and no `StringEnum` shim — the plan's contingency for those is dead and
  deliberately not implemented.
- **D2h — Only `registerTool()` may be called while a Pi extension loads.**
  `core/extensions/loader.js:135-155` installs throwing stubs for every *action* method
  (`getAllTools`, `appendEntry`, `sendMessage`, `setModel`, `getCommands`, …) until
  `Runner.bindCore()` runs; the source comments that `registerTool()` is the exception. The
  bridge therefore does its whole handshake and registration in the factory (where a throw
  is usefully fatal) but touches no other API until a handler fires. Test doubles for the
  extension API MUST throw on action methods during load — one that implemented
  `getAllTools()` as a working function hid a bridge that could not load at all.
- **D2c — The Pi bridge has zero runtime dependencies.** Pi ships no MCP client, so
  `modules/pi/bridge/agento-toolbox.js` is one. It cannot import `@modelcontextprotocol/sdk`
  or `zod`: Node resolves bare imports by walking up from the importing file, and the
  per-job build directory it is loaded from has no `node_modules` above it (the globally
  installed Pi's modules are not on that path). Validation is therefore hand-written and
  total. `RULES.md` gained a scoped rule for this artifact class (TBX-5) rather than the code
  taking a silent exception to the Zod requirement.
- **D2d — Pi's `cost_reporting` is `false` and its `num_turns` is not comparable.** Pi
  prices from its own model catalogue, and a generated `models.json` (Ollama) carries no
  rates, so a cost figure would be fiction there (same choice as codex). ⚠ Qualified by a
  live spike: `usage.cost.total` **is** populated for OpenRouter, so the "no rates"
  reasoning covers Ollama only. Capabilities are declared per **harness**, not per
  provider, so `false` stays as the conservative value — but reporting cost for
  credentialed providers is a defensible follow-up, not a closed question. `num_turns` counts Pi
  `turn_end` events, which do not mean what claude's or codex's turns mean — compare Pi
  runs only to Pi runs.
- **D2e — Model identity is verified positively, never by absence of a warning.** Pi
  resolves an unmatched model by silent substring matching on id *or* name and returns the
  highest-sorting alias, emitting nothing (`dist/core/model-resolver.js:104-127`); its
  "not found" warning fires only when nothing matched at all. So the runner compares the
  `provider`/`model` on each assistant message (`docs/session-format.md:85-86`) against
  the request and fails the job on a mismatch, and the bridge does the same in-process on
  every spawn path, setting `process.exitCode = 1` when headless. A mismatch is a plain
  run error, never a credential verdict.
- **D2f — Toolbox MCP sessions expire on an idle TTL.** They used to be dropped only via
  `transport.onclose`, but the consumer SIGKILLs a timed-out agent, so no `DELETE` is ever
  sent and the entry survived until the container restarted. This affected **every**
  harness (`/mcp` serves codex too) and cannot be fixed client-side, because SIGKILL leaves
  no chance to clean up. `toolbox/mcp-sessions.js` adds a refresh-on-request TTL and an
  unref'd sweeper.
- **D3 — Descriptors are pure data parsed off disk.** Three callers must enumerate
  harnesses before any Python import or DB access: `config:set` validating a `select`
  value, `enumerate_sandbox_packages` at install/upgrade/doctor time, and
  `module:validate` inside `setup:upgrade` (which must fail *before* the first schema
  change). So static metadata lives in `di.json`, never in the adapter class.
- **D4 — `credential_required` is the single source of truth, validated bidirectionally.**
  `true` requires a `credential_scope` **and** non-empty `registration_modes`; `false`
  must declare neither. A half-declared provider fails to load instead of failing later at
  `credential:register`.
- **D5 — One credential scope has exactly one owning harness.** `di.json` carries only a
  class path, so authenticator identity cannot be checked statically, and `module:validate`
  must work without importing Python. Sharing a pool between harnesses would need an
  explicit manifest field; until something needs it, a collision is a hard error at
  registration.
- **D6 — The caller claims the credential; the runner has no pool access.** Previously the
  runner could fall back to the pool itself, so the command it built and the process it
  spawned could end up on two different credentials. Now the credential travels in
  `HarnessRunContext`.
- **D7 — `usage_log.credential_id` is nullable.** A provider that needs no credential must
  still be observable; the row is attributed by `(harness, provider)`. The first draft had
  an early `return` in `_record_usage` that cancelled this benefit — removed, because it
  would have made exactly that class of run invisible.
- **D8 — Six files in `framework/harness/`, not twelve.** The draft split one protocol per
  file; grouping by cohesion (`descriptor`, `runtime`, `protocols`, `registry`, `manifest`,
  `subprocess_runner`) reads better and matches AGENTS.md #1 (now RULES.md CODE-3; "three similar lines >
  premature abstraction").
- **D9 — Sandbox package fields are schema-validated, NOT shell-quoted.** They are rendered
  into a Dockerfile, so a third-party `di.json` must not be able to inject shell — hence a
  regex per field plus an allow-list of managers. But `shlex.quote` was *wrong* here: the
  rendered line is `"@openai/codex@${CODEX_VERSION}"`, and quoting stops the `ARG` from
  expanding, breaking the very pin it was meant to protect. Safety comes from validation.
- **D10 — No `provider_options/base_url` field.** Speculative: nothing in tree needs a
  per-provider base URL yet, and an unused config path is a maintenance liability. Add it
  when a provider actually requires it.
- **D11 — `WorkspaceAdapter.serialize_toolbox_connection` is deliberately unconstrained.**
  Writing an `.mcp.json` is a *Claude* implementation detail. A harness that consumes the
  Toolbox as CLI flags, an extension, or env vars is equally valid, so the framework hands
  over a `ToolboxConnectionSpec` and lets the harness decide.
- **D12 — `CredentialAuthenticator` is a total protocol.** Both methods always exist so
  structural typing (`isinstance` on a `runtime_checkable` Protocol) actually passes; what
  limits the modes is the *declaration*, and an unsupported branch raises
  `UnsupportedRegistrationMode`. Replaces `hasattr` probing.
- **D13 — `capture_refreshed_credentials` joins the protocol.** The consumer used to probe
  for it with `getattr`, which silently skipped credential capture for any adapter that
  named the method differently.
- **D14 — Credential events dual-dispatch under both names.** Renaming five events would
  break third-party observers, so `dispatch_credential_event` emits the new
  `credential_*` name AND the deprecated `token_*` name, building **both** payloads from
  the same data so an observer on either name sees consistent values. Removal tracked in
  ROADMAP.md.
- **D15 — Legacy config resolution compares ORIGINS, not presence.** Pre-0.15,
  `agent_view/provider` held the harness id. Because the new `config.json` always ships a
  default harness, "harness unset" never happens — a presence test would give an operator
  carrying `CONFIG__AGENT_VIEW__PROVIDER=codex` the *default* harness plus a provider it
  does not offer. So the fallback ranks ENV > agent_view > workspace > default >
  `config.json`. A legacy value is recognised **structurally** (a provider naming a
  registered harness); two earlier attempts at this used a hardcoded `claude`/`codex` list,
  which reintroduced in the framework precisely the branch the refactor removes. A pair
  that is neither valid nor legacy now **raises** instead of silently falling back to
  Claude.
- **D16 — The data patch's harness→provider map is FROZEN in the patch.** A data patch is
  applied once and tracked permanently in `data_patch`, so it must not depend on which
  modules happen to be enabled at upgrade time: reading the harness registry would skip
  `provider=codex` rows on a deployment with the codex module disabled, and a later
  `module:enable codex` would never re-run the patch — leaving that config permanently
  unmigrated.
- **Two live bugs fixed on the way.** (a) Claude's flags lived in *two* places
  (`TokenClaudeRunner._build_command` and `ClaudeCliInvoker.headless_command`) and had
  already drifted: the invoker omitted `--mcp-config .mcp.json --strict-mcp-config`, so
  `agento run <view> "<prompt>"` started the agent with **no toolbox**. One
  `CommandBuilder` per harness makes that unrepresentable. (b) `materialize_agent_credentials`
  iterated *every* registered harness, handing a Claude view the Codex credential merely
  because the codex module was enabled — now exactly one scope is resolved (least
  privilege, AGENTS.md "Security").
- **`job.provider` added after all (reversal).** The first implementation deliberately
  skipped it — `job.agent_type` already stores the harness id, and the provider was recorded
  per run on `usage_log.provider`. Review round 2 supplied the failure that judgement had
  missed: `replay` had nothing to read, so it substituted the harness's `default_provider`
  and a run on a non-default provider replayed on the **wrong** one. Migration
  `031_job_provider.sql` adds the column (nullable — pre-migration rows genuinely do not
  know) and also widens `agent_type` to `VARCHAR(64)` to match the harness-id contract,
  which the pre-0.15 `VARCHAR(20)` would have truncated for a long third-party id.

---

## 2026-07-30 — Token-pool claim uses blocking `FOR UPDATE`, not `SKIP LOCKED`

- **The bug.** `select_token` claimed the LRU token with `SELECT id … LIMIT 1 FOR UPDATE SKIP LOCKED` followed by a *separate* `UPDATE … WHERE id = <that id>`. Under concurrency this handed the **same** token row to two workers: a tightly-synchronized 10-way burst over a 10-token pool produced only 9 distinct tokens ~⅓ of the time (MySQL 8.0.45, REPEATABLE READ). It defeated LRU fairness exactly under the concurrency the pool exists for — surfacing as an intermittent `test_concurrent_materialization` failure and reproduced deterministically in a barrier-synchronized harness.
- **Root cause.** `EXPLAIN` on the real query is `type=ALL … Using filesort` — the `(expires_at IS NULL OR expires_at > …)` / `(throttled_until IS NULL OR …)` OR-predicates (and the tiny table) defeat `idx_oauth_token_pool_select`, forcing a full-scan + filesort. `FOR UPDATE SKIP LOCKED` over a filesorted `LIMIT 1` does **not** keep the returned row exclusively locked through the follow-up `UPDATE`: concurrent claimants skip/re-read and pick the same low-`used_at` row. The docstring's claim that "`SKIP LOCKED` prevents two concurrent workers from picking the same row" was simply false for this query shape.
- **The fix.** Drop `SKIP LOCKED`; use a plain blocking `FOR UPDATE`. A concurrent claimant now *blocks* on the held row lock instead of skipping it; when the holder commits its `used_at` bump the waiter resumes with a fresh current-read and picks a *different* (now higher-`used_at`) row — serializing claims so two workers never receive the same token. Because `select_token` commits immediately, the block is only microseconds. Verified: 0 duplicates and 0 lock-wait/deadlock errors across 240+ synchronized bursts up to 6× oversubscription (5 tokens / 30 workers).
- **Alternatives considered.** (a) *Optimistic CAS loop* (`UPDATE … WHERE id=? AND used_at <=> <read value>`, iterate candidates): correct for pool ≥ workers but **deadlocks** at heavy oversubscription — it accumulates row locks across candidate `UPDATE`s within one transaction (40/40 deadlocks at 5 tokens / 30 workers). Rejected. (b) *Single atomic `UPDATE … ORDER BY … LIMIT 1` + unique claim-marker column, then select back*: correct but needs a schema migration to identify the claimed row. Rejected as non-surgical for a same-behavior fix. (c) *Index the pool to kill the filesort*: doesn't address the `SKIP LOCKED`-over-`LIMIT` release semantics and the OR-predicates still defeat the index. Rejected.
- **The `TokenResolver` retry loop stays** as a safety net. With blocking `FOR UPDATE`, `select_token` resolves contention internally and only returns `None` when no eligible row exists, so the "all locked by concurrent workers; retry shortly" branch is now rarely hit — but it remains correct defense-in-depth and its diagnostics are still accurate for the genuinely-exhausted-pool case.
- **The job-queue dequeue is unaffected and NOT changed.** `DEQUEUE_SQL` also uses `FOR UPDATE SKIP LOCKED`, but the job claim is a conditional CAS (`UPDATE job SET status='RUNNING' WHERE id=%s AND status='TODO'`) — a different, correct pattern where the status transition is the guard. (Separately noted: `_try_dequeue` does not check that `CLAIM_SQL`'s rowcount is 1 — worth a follow-up hardening pass, tracked outside this change.)
- **Regression test.** `tests/integration/test_token_pool_concurrency.py` runs 25 barrier-synchronized 10-way bursts over a fresh 10-token pool and asserts 10 distinct claims per burst (reliably red before, green after). `tests/unit/agent_manager/test_token_store.py` additionally pins that the claim SQL contains `FOR UPDATE` **without** `SKIP LOCKED`, so the race can't be reintroduced silently.

---

## 2026-07-26 — Per-view inbound `allowed_senders` for shared Outlook mailboxes (route-first authorization)

- **Only the allow-list moved per-view; DMARC and activation stay pre-route/mailbox-level.** Routing keys on the *sender*; activation keys on *addressing/summon_token* — orthogonal axes. Selecting a persona by sender and then asking "were you summoned?" would make `summon_token` dead, so activation still runs once inside `admit_mail` (pre-route) with the poll-owner's config. DMARC likewise stays global, unconditional, and pre-route; no view config may relax it. True per-persona summon (route-by-token) is deferred to a separate feature.
- **The divergence guard was NARROWED, not deleted.** `_shared_policy_divergence` still stalls a shared mailbox (`policy_divergence` `MailboxStalledEvent`) when members disagree on the five *activation* fields (`_MAILBOX_POLICY_FIELDS`) — because activation runs once with the owner's config, so a divergence would let the lowest-id view silently define activation for the whole mailbox. That guard is the mailbox's uniform activation floor (no weakest-activation-persona). Only `allowed_senders` is exempted from it; members may now legitimately differ on it.
- **The union pre-filter is auto-derived per poll, not hand-maintained.** In routed mode `admit_mail` is called with the in-memory **union** of the group's per-view `allowed_senders` (not the owner's list). This restores cheapest-first rejection *before* any routing DB/regex work (shared-fate DoS / alert-amplification mitigation), scopes the SECURITY_BREACH alert to union-trusted senders, and removes the old "hand-written union at owner scope" footgun without reintroducing manual upkeep. A post-route **per-view refinement** (`OutlookPublisher.sender_allowed`, same fail-closed matcher) then narrows to the routed-to view's own list; an unset per-view list inherits the default (agent_view→workspace→default) rather than black-holing.
- **Observability replaced the lost signal without adding an alert.** Removing the *allowed_senders*-divergence stall deleted a loud signal for a condition that is now desired, not a fault. Post-route drops (unroutable / ambiguous / per-view-allow-list) are surfaced once per poll via a **channel-generic** `InboundRouteDropEvent` (dispatched `inbound_route_drop_after`, mirroring `MailboxStalledEvent` — NOT an Outlook-named payload in the framework, per CLAUDE.md channel-agnosticism + the plain `{subject}_{verb}_{after}` core-event naming) plus a summary log; no alerting observer is wired (drops are normal traffic). A publisher-start "Effective outlook policy" log prints each view's allowed-senders **count** (never the raw patterns — PII/infra).
- **DoS caps: existing bounds suffice; no new per-poll message ceiling.** The union pre-filter (bounds router load to union-passing senders), per-sender routing memoization (one lookup per unique sender per poll), and the existing ReDoS budget on `match_ingress_identities` cover the shared-fate vector. A new hard per-poll ceiling was rejected — it would regress the bounded-load / anti-starvation behavior (`test_junk_starvation_gone_*`). Per-view cursors (a transient hold on one routed view still pins the single shared delta cursor) remain a pre-existing, orthogonal concern — deferred.

---

## 2026-07-24 — Regex + priority sender routing for shared Outlook mailboxes

- **Reuse ingress routing, no new router.** A shared mailbox UPN owned by ≥2 agent_views is polled once and each message is routed to a view by matching the normalized sender against `outlook_sender` ingress bindings (regex `fullmatch`, highest `priority` wins; a tie between different views is ambiguous → no job). Reuses `ingress_identity`, `ingress:*`, `IdentityRouter`, and the routing framework. A UPN owned by exactly one view stays byte-for-byte today's direct behavior.
- **Regex identity types are module-owned, not framework-hardcoded.** The framework holds an empty registry populated at bootstrap from each module's `di.json` `regex_identity_types`; `outlook` contributes `"outlook_sender"`. Disabling the module drops it. Both the runtime matcher and the `ingress:bind` CLI gate on one `is_regex_identity_type()` predicate — never a hardcoded string — so the framework stays channel-agnostic (CLAUDE.md #6, now RULES.md PLC-2, spirit + module-completeness).
- **`regex` dependency for a bounded ReDoS matcher — a deliberate minimal-deps exception.** Ingress patterns are admin-authored but matched against attacker-influenced senders, so catastrophic backtracking is a DoS risk. Stdlib `re` has no timeout, `signal.alarm` cannot interrupt a C-level match, and the GIL defeats thread timeouts; a per-command cron `timeout` would kill before cursor persistence (permanent mailbox pin) and miss non-cron callers. The pip **`regex`** module (self-contained C-extension, manylinux wheels — NOT google-re2/abseil) supports an operation-level `timeout=`, so the bound lives at the generic matcher `match_ingress_identities` and protects every caller. Justified like `cryptography` (a security dep). Pinned **`regex.VERSION0`** (re-compatible dialect) is used identically by the CLI validator and the runtime matcher so a pattern accepted at bind time behaves the same at match time. Dual wall-clock budget — per-pattern (~0.1s) + total-per-lookup (~0.5s) — so the whole lookup is bounded regardless of binding count; a timed-out/invalid binding is skipped (WARN by binding id via a bounded rate-limiter, never the raw pattern) and the poll advances (no pin). Process-isolation was rejected (fork storm on backlog polls).
- **PII discipline.** The router logs the sender (`identity_value`) domain-only + a short hash, and `RoutingCandidate.reason` carries `binding_ids`/`priority`/`agent_view_id` only — never the raw pattern (post-normalization it may be an email address).
- **Secret boundary (SEC-F1) is out of scope.** `bootstrap` transiently decrypts DEFAULT-scope `obscure` config in the cron/consumer/CLI — pre-existing, framework-wide, and unrelated to routing (this change adds only non-secret per-path reads). A blanket obscure-skip is both incomplete (consumer + ENV paths) and harmful (would break app_monitor's cron-side SMTP breach alert). A correct fix (a `toolbox_only` field class + all bootstrap callers + the ENV path + an app_monitor SMTP toolbox transport) is a separate security-hardening effort tracked at [docs/security/toolbox-only-secret-boundary.md](docs/security/toolbox-only-secret-boundary.md).

---

## 2026-07-18 — Process-owned SQL pool registry with tool isolation and a server budget

- **Why a process-owned registry.** MCP servers are created per session/agent_view, but the toolbox is one Node process. Library-global connections made the first MSSQL credentials win, while per-session pools would multiply connections without bound. The toolbox process now creates one `SqlPoolRegistry` and explicitly injects it through the session context into SQL adapters. Registry state is therefore shared only by deliberate dependency injection, not module-level mutable globals.
- **Pool identity and secret handling.** A pool is keyed by adapter, tool name, and the fully resolved connection config, using a process-random keyed HMAC. Different tools never share credentials; identical registrations of the same tool can reuse a pool across sessions. Raw credentials are not used as map keys or emitted in diagnostics.
- **Two independent limits.** `core/client_connection_pool_max_per_tool` (default 10, overridable per tool) caps physical client connections in one pool. `core/server_concurrency_budget` (default 10, default scope only) caps active operations across all pools for one adapter/host/port, so it does not multiply by tool or agent_view count. The process-wide wait queue is FIFO, bounded to 100 operations per endpoint, and cancellable by SQL deadline or `AbortSignal`.
- **Lifecycle and failure semantics.** A pool is closed after 30 seconds without active operations and all tracked pools are closed on `SIGTERM`. A failed close is logged without credentials and retried with bounded exponential backoff. At most one failed close is tracked per pool key and tracking stops after three failed attempts, preventing an unavailable driver from growing the registry without bound. MySQL keeps released connections reusable during the registry's idle window rather than sweeping every connection after one second.
- **Healthchecks cancel work, not just HTTP waiting.** The health runner aborts checks at its response deadline. MySQL healthchecks borrow one connection and destroy it on cancellation; MSSQL healthchecks call `Request.cancel()`. Both pass the same signal into the server-budget wait, so a timed-out health request releases or leaves the shared concurrency budget instead of starving normal tools.
- **Session-scoped execution policy.** SQL timeouts are converted and captured when each adapter is registered; no session can mutate another session's timeout. Both SQL adapters use the same conservative read-only scanner, which rejects batches and write/DDL/control keywords even behind a CTE. MSSQL remote-execution primitives (`OPENQUERY`, `OPENROWSET`, `OPENDATASOURCE`) are denied because their string arguments can mutate a linked server behind an outer `SELECT`. MySQL and PostgreSQL strings containing backslashes fail closed where SQL mode / `E'...'` semantics could make the lexer and server disagree. Database read-only users remain the second enforcement layer.
- **2026-11-20 reversal: backslashes and `REPLACE(` (relaxes the read-only scanner).** Refusing every backslash in a MySQL/PostgreSQL literal, and every `REPLACE` token, refused ordinary read-only MySQL queries (`LIKE 'a\_b'`, regex back-references, `REPLACE(col, 'a', 'b')`). The scanner now refuses only an odd backslash run directly before the closing delimiter — the one form whose literal end differs with and without `NO_BACKSLASH_ESCAPES` / `standard_conforming_strings` — and skips a `REPLACE` token that is not the first token and is followed by ASCII whitespace and `(` (the function; the MySQL statement is `REPLACE [LOW_PRIORITY|DELAYED] [INTO] tbl`, never `REPLACE(`). The ported patch tested that `(` on text where a quoted table name was blanked to spaces, so ``EXPLAIN REPLACE `t` (a) VALUES (1)`` passed; the scanner now keeps each opening quote in its output, and the lookahead does not use JS `\s` (it matches U+00A0, which MySQL reads as identifier text). SEC-9 invariants and where each is enforced after the change:

  | Invariant | Enforced by |
  |---|---|
  | One statement per call | the `;` check in `isReadOnlySql` + mysql2 `multipleStatements: false` |
  | Scanner and server agree on literal ends | odd-run-before-delimiter refusal + the doubled-delimiter rule |
  | No write/DDL/control keyword | `WRITE_KEYWORDS`, unchanged except the `REPLACE(` function (a quoted name or a non-ASCII character between `REPLACE` and `(` keeps it a write keyword) |
  | Start keyword allow-list | `allowedStartKeywords`, unchanged; token 0 is never skipped |
  | MySQL executable comments `/*! */` refused | unchanged |
  | DB read-only user as second layer | unchanged (operator config) |
- **REST registration is a startup-only capability.** `registerModuleRestApis()` receives Express `app`; per-session and health registration through `registerTools()` explicitly strips it. REST-only modules also guard on startup-only context. This prevents MCP session creation and repeated `/health` calls from appending duplicate Express routes.

---

## 2026-07-04 — Outlook privacy, reply-all, and stateless loop safety

Hardens the Outlook channel against cross-user mail exposure in a shared mailbox and against bot-to-bot loops — with **no new DB tables and no persisted thread state**. See [docs/modules/outlook.md](docs/modules/outlook.md).

- **Privacy is by construction — remove enumeration + bind reads to the triggering message, not an ACL.** The leak vector was *enumeration*: `outlook_search_messages` / `outlook_get_new_messages` listed other people's mail (subjects, senders, ids) in a shared mailbox, and `outlook_get_message` would then read any harvested id. Both enumeration tools are removed, and `outlook_get_message`/`outlook_get_attachment` are **hard-bound to the current job's own triggering message** — resolved in the toolbox from `job.reference_id` via `jobId`, with a scope-checked lookup (`WHERE id=? AND agent_view_id=? AND source='outlook'`, fail-closed). A leaked opaque id cannot read another conversation. **Since 2026-08-23 `jobId` is not caller-supplied at all** — it comes from the session's capability row (see the toolbox east-west auth entry), so the agent cannot even name another job's id — within its own run's capability (a co-tenant run's token read off the shared workspace is the residual, see zero-trust.md). Chosen over a conversation-ACL gate table (no new state); email self-quoting carries prior thread context inline, so thread-walking is rarely needed. Interactive `agento run` (no `jobId`) is a deliberate, documented **operator escape hatch**, not part of the by-construction guarantee.
- **One reply verb — reply-to-all.** For a 1:1 mail reply-all == reply; for a group thread it keeps everyone in one thread (the actual goal). `outlook_reply` replies to `(Reply-To || From) ∪ To ∪ Cc` minus the agent's own mailbox; every recipient is gated against `core/email_whitelist`, and **only whitelisted addresses ever receive the reply**. A non-whitelisted recipient is handled per **`outlook/reply_policy`** (agent_view-scoped): `remove` (default) **drops** the blocked address and sends to the rest — so one bad address in a group thread never blocks the whole conversation — while `block` blocks the whole send (the original behavior). The whitelist invariant is identical either way (a blocked address never receives mail); `remove` was made the default because block-whole silently loses the entire reply on one stray Cc, whereas `remove` still reaches the humans on the thread and reports exactly who it dropped (so it is not silent to the agent). All-blocked under `remove` sends nothing and errors (cannot reply to nobody). Applies to `outlook_reply` only — `outlook_send_mail` still blocks the whole send (there the agent chose the addresses explicitly). Targeted 1:1 mail uses `outlook_send_mail`. The single-recipient reply behavior is dropped.
- **Activation is a pure function; loop-safety is stateless fleet-mailbox detection — no thread-state table, no per-message marker.** The publisher creates a job only when the mail is `direct` (the mailbox, or a `mailbox_aliases` entry, is the sole recipient across To+Cc — strictness via `direct_requires_sole_recipient`) or a `mention` (the `summon_token`, default `@agento`, appears in subject/body-preview); otherwise it stays silent and advances the cursor. Bot-to-bot loops are broken by treating an inbound message as agent-authored when its **DMARC-verified `From` is in the fleet mailbox set** — **auto-derived** by the toolbox delta handler from the active agent_views (the union of each outlook-enabled view's resolved `outlook/outlook_mailbox_user_id`, standard fallback), never a hand-maintained list; such mail is hard-suppressed unless `allow_bot_collaboration=true`. All computed from the current message — no hop counter, no persisted state.
- **Loop detection is address-based, NOT an outbound HMAC header — because Graph makes `internetMessageHeaders` read-only after create.** The original design stamped a signed `X-Agento` header on outbound mail. Impl review established (Microsoft Graph `message` resource docs: "add custom headers only when creating a message … after the message is sent you cannot modify the headers"; the property is Read-only) that headers can only be set at **create** time, and `createReplyAll`'s JSON `message` param documents only `comment`/`body` (headers only via the MIME path) — so a reliable signed marker on the main *reply* path would require manual MIME construction. Rather than carry that complexity (and an HMAC secret), loop detection keys on the sender address: the `From` is already DMARC-gated, so it can't be spoofed into a false positive, and a false positive only ever *suppresses* a reply (safe direction). This also removes the need for any loop-marker secret entirely (no `OUTLOOK_LOOP_MARKER_SECRET`, no `stamp_loop_marker`), so the SKILL.md §5a secret-decryption concern does not arise for loop-safety at all. Companion fix retained: the Outlook publisher reads its non-secret fields via per-path `.get()` (never `get_module("outlook")`) so it never resolves the Graph secret. Trade-off: the fleet is scoped to **this deployment's** agent_views — a cross-**deployment** peer's mailbox is not part of the auto-derived set, so intra-deployment loops (the primary risk) are covered with **zero config**, while cross-deployment ones fall back to the activation rule.

---

## 2026-06-19 — Bitbucket Cloud PR-review channel (`src/agento/modules/bitbucket/`)

A new core, disableable channel that watches an agent's open Bitbucket Cloud PRs and queues review work, modeled on the Outlook channel (Python publisher + toolbox token boundary) with **zero framework edits**. See [docs/modules/bitbucket.md](docs/modules/bitbucket.md).

- **D-1 routing by per-view config, not the router.** The agent_view's `bitbucket_account_uuid` + `repo_allowlist` *is* the binding (mirrors Outlook's mailbox). The ACC's optional explicit bind is met by the existing generic `ingress:bind bitbucket <account_uuid> <agent_view_code>` (zero new code); the publisher does not depend on it.
- **D-2 checkout+push uses the agent_view's configured SSH identity — a different credential from the API token.** (Reworded 2026-08-25: the push identity is `agent_view/identity/ssh_private_key`, **loaded into a per-run `ssh-agent` and never written to disk**; `workspace_build` no longer carries it — see D-SSH-1.) The token (toolbox-only, never agent-reachable) drives all REST work; the SSH key is the agent's own push identity, "opt-in" by being configured. The module does **not** gate git push and the git layer is **not** module-allow-list-enforced (the API write surface is); this boundary is documented rather than overclaimed.
- **D-3 no schema migrations** — reuse `job` (incl. `requester_*`), `core_config_data`, `ingress_identity`.
- **D-4 onboarding requires a reachable toolbox to verify-before-save.** Keeps every Bitbucket API call inside the toolbox (the "Python must not hold the token" rule applies to onboarding too). If the toolbox is unreachable, onboarding verifies nothing and saves nothing; the offline path is manual `config:set`.
- **D-5 the toolbox is the authorization boundary, with NO framework/toolbox edit.** `enabled`, workspace, `account_uuid`, `repo_allowlist` are resolved from scoped config and enforced on every REST + MCP call; caller args/body may only narrow, never authorize. REST handlers call `loadScopedDbOverrides` themselves → have `agentViewMeta` → fail closed (404) on an unknown `agent_view_id`. MCP tools cannot see `agentViewMeta` and the agent (same Docker network as the toolbox) can in principle open its own session with a different/omitted `agent_view_id` — the **framework-wide N5-2 internal-caller-auth gap shared by Jira and Outlook**, explicitly out of scope for this port. **Closed framework-side on 2026-08-23** (see the entry above): an MCP session now needs a capability token and takes its `agent_view_id` from that row, so MCP *does* refuse a forged view claimed on a session's own capability. The module-level guarantee is unchanged: token toolbox-only; tools opt-in per scope; every read/write bounded to the resolved `repo_allowlist` (fail-closed by config-absence). **Token confinement (hardened in impl review round 2):** the API token is **only ever decrypted in the toolbox** — it is never stored at DEFAULT scope (so the framework's `bootstrap()`, which resolves DEFAULT-scope obscure config in the cron process, never decrypts it), and the publisher resolves only non-secret fields via per-path `.get()` (never `get_module()`, which would resolve the token field). Bitbucket config is therefore always agent_view-scoped (see D-11 update).
- **D-6 API-token scopes are the granular 2026 names, listed explicitly with no implication** (unlike OAuth, API-token scopes do not grant one another): `read:user:bitbucket`, `read:repository:bitbucket`, `read:pullrequest:bitbucket`, `write:pullrequest:bitbucket` — NOT the deprecated `pullrequest`/`pullrequest:write`/`repository` names. `write:repository` is not requested (no API repo writes; push is SSH).
- **D-7 two registered channel instances, `.name` == published `job.source`.** The framework resolves a job's channel via `get_channel(job.source)` keyed on the instance `.name` (registry.py / consumer.py). Distinct sources are required for `skip_if_active` lane independence, so `di.json` registers `BitbucketCommentsChannel` (`bitbucket-comments`) and `BitbucketChangesChannel` (`bitbucket-changes`), both subclassing a shared `BitbucketPromptChannel`. A single `.name == "bitbucket"` channel would make every job fail at `get_channel`.
- **D-8 changes-requested detection via the `/activity` event log, not `participants[]`, order-independent.** `participants[].participated_on` is an approval/last-comment timestamp, not the changes-requested time, and cannot disambiguate multiple reviewers. The fast lane reads a bounded `/activity` window, keeps all non-agent `changes_request` events, and takes `max(date)` client-side (does not assume API sort order). `participants[]` is a cheap pre-filter only. Symmetrically, `last_commit_on = max(commit.date)` over a bounded commits window (not `values[0]`; empty list ⇒ null).
- **D-9 toolbox write-tool hardening (module-only, exceeds the Jira/Outlook bar).** Write tools re-fetch the PR and reject `state != OPEN` (also makes "closes mid-work" a clean no-op); `create_pr` validates BOTH `source.repository` (forks/cross-repo — the API accepts it) and the destination repo against the allow-list.
- **D-10 method-aware `bbFetch` retry.** Retry on 429 for any method (request not processed); retry on 5xx for idempotent GET only — mutating POSTs do not auto-retry on 5xx, to avoid duplicate comments/PRs. `Retry-After` honored; capped exponential backoff.
- **D-11 multi-view DEFAULT-scope fan-out guard.** `run_lane` reads each view's *effective* (fallback) config, so a DEFAULT-scope Bitbucket config in a >1-view deployment would make every view resolve the same account/repos and publish the same PR per view. Guard: with >1 active view, a view is processed only if `account_uuid` AND `repo_allowlist` are set at its OWN agent_view scope (direct `core_config_data` check); DEFAULT-only views are skipped (logged, not errored). `is_complete()` mirrors this so onboarding never reports "complete" for a setup `run_lane` would skip — "complete" always implies "will actually publish". Defense-in-depth: the global idempotency-key uniqueness (`INSERT IGNORE`) still prevents literal duplicate jobs even if misconfigured. **(Update — impl review round 2:)** the original "single-view deployments may use DEFAULT" convenience is **removed on security grounds** (see D-5): Bitbucket config is **always agent_view-scoped**, because a DEFAULT-scope token would be decrypted by the framework's `bootstrap()` in the cron process. Onboarding always writes at the owning view's scope (auto-selects the sole active view, prompts when several, refuses when none); `is_complete()` requires the token + `account_uuid` + `repo_allowlist` at a view's own agent_view scope (workspace/email may inherit DEFAULT/ENV).

---

## 2026-06-19 — Outlook poll progress tracked by a Graph delta cursor, not `isRead`

- **The problem.** The publisher polled each mailbox `isRead eq false` with a fixed `$top` window, oldest-first. Rejected mail (not allow-listed / DMARC-not-pass) was left unread forever, and published-but-unfinished mail also stayed unread, so the front of the window clogged and valid mail behind it was permanently starved. The root coupling: the poll tracked *what was read*, not *what it had already evaluated*.
- **The change.** A durable per-mailbox **delta cursor** (`outlook_poll_cursor`, the module's first `sql/` migration, keyed by the normalized mailbox UPN — the same key as the `seen_mailboxes` dedupe). The publisher loads all cursors, the toolbox resumes `mailFolders/Inbox/messages/delta` from the stored cursor (paging `@odata.nextLink` to the end — no fixed-window truncation) and returns new/changed mail + the next `@odata.deltaLink`; the publisher gates+publishes, then writes the cursor back **only after** publishing. `isRead` reverts to meaning only "the agent finished"; the publisher never mutates the mailbox.
- **Persist-then-advance, with a transient hold.** The cursor advances past terminal outcomes (published; spoof-rejected) and past every non-pass DMARC class — `none`/`bestguesspass`/`temperror`/not-allow-listed mail (so junk can't re-clog and Graph load stays bounded). It is **held** (not advanced) only on genuinely transient conditions — a publish exception or a toolbox/Graph error — so those batches are re-evaluated next poll. Nothing is ever marked read or recorded as permanently skipped, so a cursor resync re-evaluates everything against the current allow-list/DMARC with `idempotency_key` preventing duplicate jobs.
- **`temperror` advances, it does not hold (corrected in review).** A DMARC verdict — including `temperror` — is read from the **immutable receipt-time `Authentication-Results` header**; it is never re-evaluated on re-fetch. Treating `temperror` as "transient → hold" therefore pins the cursor *forever* (the same message re-surfaces every poll, the held delta grows without bound, eventually `502`-stalls the mailbox) — the exact bug this change fixes, reintroduced. So a frozen non-pass verdict is a *persistently non-terminal class*: it advances unpublished (re-evaluable only via a deliberate resync), not held.
- **Bounded-load vs re-evaluate-forever tension (resolved).** A single deltaLink advances past *everything* it returned; holding it to re-surface one message re-fetches "all changes since that link", which grows without bound if a never-resolving message pins it. Bounded load is the primary bug being fixed, so it wins: persistently non-terminal classes (incl. any frozen non-pass DMARC verdict) advance (re-evaluable only via resync), and only genuinely transient signals (a publish exception, a toolbox/Graph error) hold.
- **Store the full `@odata.deltaLink`, replayed as-is.** Microsoft's contract is explicit — the state token is *opaque*; "save and apply the **entire** `@odata.deltaLink` URL". An earlier opaque-`$deltatoken`-reconstruction design was rejected for relying on undocumented behaviour.
- **The replayed cursor is validated to the resolved mailbox before any token-bearing fetch.** The `cursors` map arrives in the REST body (a route reachable by the zero-trust agent) and is fetched with the Graph **app** token, which can read any mailbox. So the toolbox proves (with a *total*, never-throwing validator) the deltaLink is an `https://graph.microsoft.com` `…/users/{resolvedMailbox}/mailFolders/{folder}/messages/delta` URL with no embedded credentials **and a `$deltatoken`**; a foreign/malformed/token-less cursor is discarded → full base enumeration. This closes SSRF (token exfil to another host) and cross-mailbox reads (replaying another mailbox's deltaLink) while staying contract-compliant. The folder segment is left unconstrained (Graph resolves `Inbox` to an opaque folder id); the open risk is a tenant echoing the user object-id instead of the UPN (degrades to full enumeration each poll — bounded-load only — with a documented mitigation).
- **Resync is fail-closed on every stale-cursor signal.** A `410` *or* a `40x` carrying `error.code` `syncStateNotFound`/`resyncRequired` (parsed server-side, never surfaced) triggers a full re-enumeration. DMARC headers, if absent from a delta item, are hydrated via a per-message GET; an unverifiable verdict returns `502` so the cursor is held — DMARC can never be silently skipped.
- **The agent read tools enforce the same gate as the publisher (added in review).** `outlook_get_message`/`outlook_search_messages`/`outlook_get_new_messages` previously filtered only by `allowed_senders` — but the `From` header is forgeable, so a spoofed allow-listed sender on a **DMARC-failing** email (which the publisher correctly refuses to turn into a job) was still **readable** by the agent: a prompt-injection surface. The read tools now require an allow-list match **and** a DMARC `pass` (verdict from the immutable `internetMessageHeaders`, parsed with the shared `parseDmarcVerdict`), fail-closed — exactly mirroring the publisher gate. A Graph message **collection** does not reliably return `internetMessageHeaders` (unlike a single-message GET), so `search`/`get_new` **hydrate** the verdict via a per-message GET when the listing omits it — bounded to allow-listed senders (junk is never hydrated), mirroring the delta handler's hydration. `restrict_read_to_allowed_senders=false` still bypasses both checks (documented opt-out). `outlook_reply`/`outlook_send_mail` are unchanged (outbound, recipient-whitelisted); `outlook_mark_processed` is unchanged. **(Superseded 2026-07-04: `outlook_search_messages`/`outlook_get_new_messages` were removed, `outlook_reply` is now reply-all, and `outlook_get_message`/`outlook_get_attachment`/`outlook_reply`/`outlook_mark_processed` are all bound to the triggering job's message — see the 2026-07-04 entry above.)**
- **`parseDmarcVerdict` reads a token-anchored `dmarc=` (hardened in review).** The verdict regex is anchored to a real `Authentication-Results` token boundary (`(?:^|[\s;])dmarc=`) so a literal `dmarc=pass` substring inside an attacker-influenced field (a quoted local-part, `smtp.helo`, an `x-dmarc=` key) cannot forge a pass.
- **Contained.** Outlook module + toolbox only; no framework branching. The publisher path is GET-only (`list_delta`), so zero mailbox mutation is structural.

---

## 2026-06-18 — Outlook routing: the mailbox identifies the agent_view (per-agent_view mailboxes)

- **The change.** The Outlook channel moves from one global mailbox fanned out by sender (`resolve_agent_view` + `ingress:bind email`) to N mailboxes, one per agent_view, mirroring the Jira per-agent_view toolbox contract. The `outlook:publish` cron loops `get_active_agent_views` in id order; per view it resolves the scoped `OutlookConfig`, polls the toolbox passing only `agent_view_id` (the toolbox resolves the mailbox + Graph secrets via `loadScopedDbOverrides`), and publishes that mailbox's authorized + DMARC-passing messages directly to that view. Python holds zero Graph secrets (zero-trust boundary unchanged).
- **Why.** Routing by sender forced an `ingress:bind email <sender> <view>` rule per correspondent and could not express "this mailbox belongs to this agent_view". Binding the mailbox to the view is the natural identity for email and matches how Jira already scopes per-agent_view polling. `allowed_senders` + DMARC remain purely the inbound **security** gate, not routing.
- **Toolbox `agent_view_id` is fail-closed.** `/api/outlook/unread` accepts an absent/null `agent_view_id` as the global scope (single-view / onboarding path), but a *supplied* id must be a positive integer that resolves to an existing agent_view — otherwise it returns `400`/`404` and does NOT fall back to the global mailbox (else a bad id could expose a default mailbox or enable cross-view probing, since the response now also returns the resolved mailbox UPN for dedupe). A strict superset of `jira/toolbox/api.js`, justified because Outlook's response carries a mailbox.
- **Shared mailbox ⇒ lowest agent_view id wins.** Iterating in id order plus a `seen_mailboxes` set (keyed by the resolved, lower-cased, non-secret UPN the toolbox returns) means two views pointing at the same inbox produce one set of jobs under the lowest-id view; the idempotency key (`outlook:mail:{message_id}`) is the backstop. The redundant Graph fetch for the second view still happens (a view's mailbox is only known from its own response) but creates no duplicate job — cheap and rare, accepted.
- **DMARC non-pass is split into spoof vs recordless.** An explicit failure (`fail`/`quarantine`/`reject`) on a domain that publishes a DMARC policy is a probable spoof → `SECURITY_BREACH` log + a framework `security_breach_after` event (app_monitor's `SecurityBreachAlertObserver` emails ops when configured). Any other non-pass (`none`/`bestguesspass`/`temperror`/missing) is just a recordless domain → info log, no breach, no alert. Both still leave the message unread (fail-closed); only a confirmed `pass` publishes. This avoids flooding the breach marker with EOP's `bestguesspass` on every poll.
- **`ingress:bind` / `resolve_agent_view` stay in the framework** for other channels (Teams, API); they are simply inert for Outlook now. Existing sender-based email bindings are harmless and removable with `ingress:unbind`. No data migration: a pre-existing global mailbox at `default` keeps working for a single-view deployment and acts as a deduped shared fallback in multi-view ones.

---

## 2026-06-17 — Outlook certificate auth: PEM stored encrypted in the DB, not a mounted file

- **The problem.** The original cert option (2026-06-16 entry below) built `ClientCertificateCredential` from `outlook_cert_path` — a filesystem path that had to be a PEM **mounted into the toolbox container**. But nothing in the managed compose mounts it: the operator had to hand-edit `docker-compose.override.yml` to add a read-only volume, then enter a container-side path. The onboarding prompt ("Path to certificate PEM (mounted into the toolbox)") implied a mount that did not exist — an undocumented, error-prone step, and inconsistent with how every other secret (client secret, SSH key) is handled.
- **The cert is now an `obscure` config value holding the PEM contents.** `outlook_cert_pem` (and optional `outlook_cert_password`) are `obscure` fields — AES-encrypted at rest in `core_config_data`, decrypted by the toolbox config-loader exactly like `outlook_client_secret` and the agent_view SSH key. `graph-auth.js` passes the decrypted contents straight to `@azure/identity` as `new ClientCertificateCredential(t, c, { certificate: pem, certificatePassword })` — the library accepts PEM **contents**, not just a path — so there is no file and no volume mount. Onboarding reads the pasted PEM (multi-line, terminated by an `END` line), validates it contains **both** a certificate block and a private-key block (Azure requires both; a cert-only paste otherwise fails opaquely at token acquisition), and stores it encrypted.
- **Switching auth methods clears the other branch's credentials, atomically.** Because the certificate takes precedence over the client secret when both are present, a re-onboarding that switches methods must delete the credentials it is not using — otherwise stale material silently wins. Onboarding issues those `config_delete` calls in the **same transaction** as the chosen-credential writes (before the single `conn.commit()`), so the immediately-following Graph verification — which reads via the toolbox's own DB connection and sees committed rows only — observes the cleaned state. Operators who configure manually (bypassing onboarding) must `config:remove` the unused keys themselves; the docs say so.
- **This supersedes the cert-path mechanism described in the 2026-06-16 entry.** `outlook_cert_path` is removed, not migrated (a path cannot be auto-converted to PEM contents); deployments that used path-based cert auth must re-run onboarding or set `outlook/outlook_cert_pem`. Cert config is at `scope='default'`; no data patch.

---

## 2026-06-16 — Outlook email channel: DMARC-gated, allow-listed inbound authorization

- **The problem.** Porting the Outlook/Microsoft-Graph channel from the sibling `k3-agent` project gave us a working mailbox poller, but k3 turned *every* unread email into a job — no sender authentication, no allow-list. For an external, unauthenticated channel that can auto-reply, that is a spoofing and abuse vector. The requirement: an inbound email creates a job **only** when its `From` is on an explicit allow-list **and** it passes DMARC.
- **Graph auth supports BOTH certificate and client secret, selected by config (via `@azure/identity`).** k3 used a mounted PEM (`ClientCertificateCredential`); the original plan defaulted to a client secret stored as an `obscure` config value. We support both: `graph-auth.js` builds a `ClientCertificateCredential` when `outlook_cert_path` is set, else a `ClientSecretCredential` from `outlook_client_secret` (cert wins when both present). This adds `@azure/identity` as a direct toolbox dependency but lets a deployment use whichever credential its Azure app registration permits. Token-acquisition errors are sanitized (code only — never the raw provider/cert detail).
- **Whitelist is a dedicated `outlook/allowed_senders` config, separate from routing.** Rather than overloading ingress binding as the implicit gate, the allow-list is an explicit, Outlook-owned security control (comma-separated, core `matchesWhitelist` glob semantics, **empty ⇒ block all / fail-closed**). Routing to an `agent_view` is still the framework's job (`resolve_agent_view` via `ingress:bind email …`). The redundancy is deliberate defense-in-depth for an external channel: the allow-list answers *who is authorized*, ingress answers *which agent_view handles them*.
- **DMARC is read from the FIRST `Authentication-Results` header (anti-spoof).** The toolbox unread endpoint adds `internetMessageHeaders` to the Graph `$select` and parses the **first** `Authentication-Results` header's `dmarc=` verdict. Exchange Online Protection prepends its own authoritative header at inbound ingestion, so the topmost is trusted; any lower `Authentication-Results` may be attacker-supplied and is ignored — trusting it would let a spoofer forge `dmarc=pass`.
- **The publisher gate (strict order): normalize → allow-list → DMARC → route → publish.** A non-allow-listed sender is ordinary non-routing (skip, info log of domain only, no breach). An **allow-listed** sender that fails (or lacks) DMARC is a probable spoof → a greppable `SECURITY_BREACH` error log (structured `event=security_breach reason=dmarc_not_pass`), **no publish**. A passing, allow-listed, routed sender publishes one job with the `From` stored in `job.requester_email` and `requester_trust = domain` (DMARC pass cryptographically aligns the From domain — stronger than the `claimed` default). DMARC enforcement is **unconditional and not configurable** — there is no `require_dmarc` opt-out. An earlier iteration exposed `require_dmarc` as a config flag (a local-testing escape hatch); it was removed because a bypassable spoofing gate on an external, auto-replying channel is not worth the risk, and a misconfigured `require_dmarc=0` in production would silently disable the anti-spoof protection.
- **The secret never enters the Python registry.** `OutlookConfig` deliberately omits the tenant/client/secret/cert/mailbox fields (exactly as `JiraConfig` omits `jira_token`): all Graph credentials and HTTP live in the toolbox (the zero-trust boundary). The Python side only carries `enabled`, `poll_top`, `allowed_senders`.
- **Generic workflows promoted to the framework.** `TodoWorkflow`/`FollowupWorkflow` were owned by `jira` but are channel-agnostic; they now register as framework defaults (before the module loop, so a module can still override) so the Outlook channel reuses them without an `outlook → jira` dependency or a workflow-registry collision.
- **Deferred.** Internal-caller auth for toolbox REST endpoints (`/api/outlook/unread`, like `/api/jira/*`) is a framework-wide concern tracked separately; the residual exposure is bounded (only `agento-net` containers, route removed on module-disable, errors sanitized).

---

## 2026-06-15 — Claude OAuth credential write-back + non-clobbering capture persistence

- **The bug.** Claude OAuth subscription tokens silently rotted. The CLI rotates `.claude/.credentials.json` in place during a run, but each job uses an ephemeral HOME re-seeded from the DB; without a write-back the rotated (single-use) refresh token was discarded and the next run replayed an invalidated token → daily `401 Invalid authentication credentials`. `ClaudeConfigWriter` had no `capture_refreshed_credentials`, so the consumer's provider-agnostic post-run hook resolved to `None` for Claude.
- **Clarification (2026-08-04).** The phrase-tightening described below was correct — the
  match really was narrowed from a bare `401` to the specific string. The defect this entry
  did not catch is that the specific string was left in the **poison** list, where rule 1
  shadowed the transient rule that already classified it; see the 2026-08-04 entry.
- **Parity fix.** Added `ClaudeConfigWriter.capture_refreshed_credentials` (mirrors the Codex writer): on a real `refreshToken` rotation it persists the refreshed credentials. The writer is registered via `di.json`, so no framework wiring was needed to dispatch it.
- **The hook never committed.** `get_connection` sets `autocommit=False`, and the shared capture hook closed its connection without committing — so the write-back (Claude's *and* Codex's, which was thus a silent no-op too) was rolled back. Fixed with one agent-agnostic `_conn.commit()` after a successful capture, matching the in-file `_handle_auth_failure` convention.
- **Capture must not resurrect operator state.** `register_token`'s upsert forces `enabled=TRUE`, `status='ok'`, `error_msg=NULL` — right for interactive (re)registration, wrong for *automatic* capture: once the hook commits, it would silently re-enable a token an operator disabled/quarantined mid-run. Added `update_refreshed_credentials(conn, token_id, credentials)` — a targeted `UPDATE` of only `credentials`/`expires_at` by id that preserves operator/health columns. **Both** the Claude and Codex writers use it (making the hook durable turned Codex's pre-existing `register_token` call into an *active* clobber, so Codex switched in the same change).
- **Why `expires_at` is left NULL for Claude.** `claudeAiOauth.expiresAt` is the ~8h *access*-token expiry in epoch **ms**. `select_token` treats `expires_at` as a hard "unusable after" filter and nothing proactively refreshes outside a job run, so populating it would retire a still-refreshable token after an idle gap — re-breaking the self-heal. Capture **explicitly** sets `expires_at = None` rather than relying on `_coerce_expires_at` dropping the ms value (that accident wouldn't protect a legacy/manual seconds- or ISO-valued `expires_at`). Proactive refresh is a separate daemon, out of scope.
- **Auth-error phrase tightened.** `AUTH_ERROR_PHRASES` now matches the specific `401 Invalid authentication credentials` rather than a bare `401`, so transient non-credential 401s no longer poison the token (a bare `401` flipped `status='error'` and quarantined an otherwise-healthy token). *(Superseded 2026-08-04: the specific phrase was removed from `AUTH_ERROR_PHRASES` entirely — it belongs on the transient path.)*

---

## 2026-08-04 — Every tool is declared, visible and individually switchable

- **The defects.** The admin Tools screen and `tool:list` enumerate `module.json` `tools[]` only, but
  most toolbox tools are registered imperatively with `server.tool(...)` and were never declared —
  **37 live tools were invisible** (D1). Worse, `jira` and `core/browser` gated on a single
  module-level `isToolEnabled('<module>')` early-return, so their per-tool `tools/<name>/is_enabled`
  keys were **dead** (D2). The trigger: a Service Desk agent posted a public customer-facing comment
  because `jira_internal_comment` was invisible-and-off while `jira_add_comment` could not be
  disabled without also killing `jira_get_issue`.
- **Declaration is now total.** Every tool a module can register is named in its `tools[]` — including
  all **26** `browser_*` tools — the set `@playwright/mcp` actually exposes under the flags
  `playwright-client.js` starts it with (`--caps devtools`), most of them proxied under a computed
  name. That set is NOT the package README's: scraping the README declared 12 tools production
  never exposes and missed 2 it does, leaving those 2 invisible and gate-denied.
  `jira` declares its master plus 9 tools. `core` declares 29 entries (2 core tools, the `browser` master, and 26 browser tools).
- **`tools/jira/is_enabled` was KEPT, not split.** `resolveConfigValue` checks ENV first, so an
  operator's `CONFIG__TOOLS__JIRA__IS_ENABLED=0` cannot be migrated by any data patch — retiring the
  key would have silently *granted* eight tools. Faithful DB migration was also not expressible:
  `default master=0` + `agent_view master=1` means enabled today, and under `master=1` a same-scope
  per-tool `0` was dead, so neither dropping nor copying rows preserves behaviour;
  `jira_get_attachment`'s effective value was `master AND own_key`, which no single-row copy
  reproduces. Accepted delta: a previously-dead per-tool jira key now takes effect.
- **The master became declarative (`requires`), not hand-written.** A `tools[]` entry may declare
  `requires: "<tool>"`. `registerTools`' gate walks the chain and fails closed on a cycle; Python's
  new `framework/tool_enablement.py` resolves the same declaration so the Tools screen annotates a
  blocked child `(blocked by jira)` and `tool:list` prints the **effective** status. One declaration,
  two languages, so the display cannot contradict the runtime. `jira.js` and `browser.js` both lost
  their module-level early-return — the rule now has **zero** exceptions.
- **`core/playwright_tool_whitelist` was retired.** A comma-separated Config string was a second
  gating mechanism the Tools screen could not render, which is precisely what left its browser tools
  invisible and un-togglable. It is deleted; a data patch converts DB values into per-tool `is_enabled`
  rows. Safe because the whitelist shipped empty ("deny all"), so the new keys default off and nothing
  is granted. A **DB**-set whitelist is translated per scope with an explicit on/off for every name —
  the whitelist was one scope-resolved value, so writing only the enabled ones would let a narrower
  child list inherit the parent's extras. Stale `tools/browser_*/is_enabled` rows (which `tool:enable`
  could always create, dead under the old gate) are cleared at every scope first. An **ENV**-set
  whitelist is deliberately not migrated: `setup:upgrade` runs in the cron container and cannot read a
  toolbox-container variable reliably, and converting it to permanent DB grants would widen durable
  state — so it fails toward *disabled* and the operator re-enables explicitly.
- **Alternative rejected: a `dynamic_prefix` pattern.** Declaring one `browser` switch plus a
  `browser_` prefix marker would have kept the whitelist, left those tools off the screen, and made a
  *pattern* a runtime authorization rule — which authorized any module for `browser_*` and needed a
  per-module gate factory to contain. Enumerating the names deleted more code than it added.
- **Anti-drift is two-sided.** `module:validate` (so `bin/test` and `setup:upgrade`, which aborts
  before any DB change) errors on a literal `server.tool('x')` missing from `tools[]`, a `requires`
  cycle or dangling reference, a duplicate tool name (same-module or cross-module), and a `config.json`
  `tools/<name>/is_enabled` default the module does not own. The cross-module check lives in a shared
  `validate_tool_namespace` helper because `setup._validate_manifests` validates module-by-module and
  would otherwise never run it. At runtime `registerTools` WARNs per-module on a registered-but-
  undeclared name — the backstop for a computed name, e.g. one a future Playwright version adds.
- **Two checks, because each catches what the other cannot.**
  - **`toolbox/tests/tool-declaration.test.js` is the exact one.** It *executes* every shipped
    module's `register()` with a recording server and asserts nothing registers that the manifest
    does not declare, feeding the real `@playwright/mcp` tool list through the passthrough loop so a
    version bump that adds a tool fails there. Its coverage guard is exhaustive and keyed by FULL
    path — every `toolbox/*.js` must be a listed registrar, a listed route-only file (*proven* to
    make no `server.tool` call and no `export *`), or a listed support file (*proven* to export no
    `register`, over-matching `export *` and destructured exports since production invokes any
    function-valued `register`). Path keying matters: a bare `api.js` would auto-exempt every
    future module's, including one that re-exports a registrar.
  - **`module:validate` (so `bin/test` and `setup:upgrade`) is a BEST-EFFORT pre-flight that can
    only MISS.** It scans toolbox JS textually — skipping comments and string/template literals,
    requiring an identifier boundary before `server`, accepting the quoted argument only when `,`
    or `)` follows — and catches the common case, including in a deployment's own `app/code`
    modules, which is why it is worth running before any DB change. On any other `/` it abandons
    the line. That is the whole design: deciding whether a bare `/` is division or a regex is a
    full lexical-goal problem (ASI, brace grammar, postfix operators and the enclosing construct
    all feed it), three successive token heuristics were each defeated by valid JavaScript, and
    since this raises a FATAL error the only acceptable failure direction is a miss — a false
    positive would abort a customer's upgrade over correct code. Making it exact would mean adding
    a standards-compliant JS parser to the Python dependencies; deliberately not done (simplicity
    over completeness), with exactness provided by the executing test above.
- **Why the admin list is not derived from the running toolbox.** Python cannot import the toolbox JS
  or enumerate an upstream MCP server's tools without starting it, so manifests stay the source of
  truth and drift is prevented on both sides instead.

---

## 2026-06-04 — Tools and skills are opt-in (disabled by default), resolved through the one config service

- **The problem.** Registered tools and synced skills were available to every agent_view by default: the gate (`isToolEnabled`, `get_enabled_skills`) treated "no `is_enabled` row" as enabled. Enabling was therefore opt-out — you could only ever *remove* access. For a fleet whose tools carry credentials (BI warehouse, Magento prod, NAV ERP, WMS), dropping in a module silently granted the whole fleet access.
- **Inverted the default to opt-in.** A tool/skill is available only when its resolved `is_enabled` value is `1`. Missing → disabled; `1` → enabled; `0` → disabled (explicit; an agent_view/workspace `0` overrides an inherited `1`, since the scope chain is merged into one value before the check).
- **Resolution goes through the single config service in each language — no bespoke gate logic.** `isToolEnabled` (JS) previously hand-indexed the merged DB map, ignoring ENV and `config.json`. It now resolves `tools/<name>/is_enabled` through `config-loader.js`'s standard **ENV → DB → config.json** fallback (`resolveConfigValue`), the mirror of Python's `ScopedConfigService`. Python gating likewise routes through `ScopedConfigService` (the source of truth for the merged scope chain): tool reads use `.get()` (snake_case names → dash-safe, full fallback); skill reads use the service's merged `.overrides` because skill names may contain dashes (e.g. `git-workflow`) and `.get()` path-normalizes dashes.
- **Two-tier defaults via `config.json`.** Because the gate now consults `config.json`, a module can ship a first-class tool **enabled by default**: `core/config.json` enables `email_send`, `browser`, `schedule_followup`; `jira/config.json` enables the `jira` group. Credentialed/customer adapter tools (BI/Magento/NAV/WMS) ship no default → stay **opt-in** (off until an explicit DB `1`). A DB `0` at any scope still disables a first-class tool. This keeps least privilege exactly where the issue wanted it (credentialed datastores) while the agent's built-in toolkit works out of the box. Skills carry no per-skill `config.json` default, so they remain fully opt-in.
- **~~Known asymmetry~~ — FIXED (see the 2026-08-04 entry).** The JS runtime gate merges every module's `config.json` by literal path, so it honors `tools/<name>/is_enabled` defaults; Python's `ScopedConfigService` resolved `config.json` by parsing the path's module, so it did **not** resolve these module-agnostic defaults. The original note called this invisible in practice *because* the first-class tools were not declared in any `module.json` — a premise that stopped holding the moment they were declared, at which point Python would have rendered every live tool as **disabled**. `ScopedConfigService._resolve_config_json` now falls back to `_resolve_literal_config_json`, mirroring `loadConfigDefaults()` including its last-module-wins order; global tool-name uniqueness plus owned `config.json` defaults (both `module:validate`-enforced) make that order unobservable.
- **No DB migration, no backfill.** Stored `0`/`1` values keep their meaning — only the interpretation of "missing" flips. A backfill would also be awkward: skills aren't in `skill_registry` until `skill:sync`, which runs *after* data patches in `setup:upgrade`.
- **Enablement UX.** `tool:enable`/`skill:enable` already write `1`/`0` at a scope (unchanged). Added two admin TUI screens (Textual `SelectionList`): a **Skills** screen (single alphabetical checkbox list) and a **Tools** screen (manifest-declared tools grouped into sections per **toolset**, each with a "toggle all"). A tool's toolset is a required `toolset` field on its `module.json` declaration — enforced by `agento module:validate`, `bin/test`, and `setup:upgrade` (which validates enabled manifests up front and aborts before any DB change); the Tools screen falls back to the module name only as a defensive runtime default. It's purely a grouping label with no resolution effect — `module_loader` carries it through as a raw key. Checkboxes reflect the resolved value at the selected scope; inherited enables are annotated. Convention-registered JS tools (email/browser/jira/schedule) are now declared and listed too — see the 2026-08-04 entry.

---

## 2026-06-02 — Per-run HOME credential materialization and microsecond token LRU

- **The bug.** A shared build HOME could carry provider credential files while token selection happened per run. With mixed same-priority tokens, one run could select an API-key token but inherit an OAuth file copied from the build, or parallel manual runs could collide on the same artifacts path.
- **Per-run HOME is authoritative.** The consumer and `agento run` now use the same run-preparation path: select one token, copy the current build into a unique artifacts directory, copy the provider-declared persistent state in (since 1.0 a copy, copied back after the run, not a symlink: a run uid gets its run dir only), write only the selected token's credentials into that artifacts HOME, and spawn the agent with `HOME=<artifacts_dir>`.
- **Framework stays agent-agnostic.** The framework asks each provider's `ConfigWriter` for persistent paths, credentials, and runtime env. Claude-specific OAuth cleanup and Codex-specific auth file formats remain in their modules.
- **LRU fairness under concurrency.** `oauth_token.used_at` is `DATETIME(6)` and selection stamps with `UTC_TIMESTAMP(6)`. The existing order (`priority`, never-used first, oldest `used_at`, `id`) remains, but microsecond precision plus retry-on-contention avoids ten rapid `FOR UPDATE SKIP LOCKED` claims collapsing onto one low-id token.
- **Build credentials kept only for compatibility.** Runtime correctness no longer depends on credential files in build dirs; each run re-materializes the selected token into its own HOME.

---

## 2026-05-14 — `AGENTO_*` prefix for cron container env vars

- **The bug.** Cron entrypoint persists docker env to `/opt/cron-agent/env` through a prefix whitelist (`MYSQL_|TZ=|DISABLE_LLM=|PROVIDER=|CONFIG__|AGENTO_|PYTHONPATH=`) because the consumer is launched via `su - agent`, which wipes the parent environment. `CONSUMER_MAX_WORKERS`, `CONSUMER_POLL_INTERVAL`, and `JOB_TIMEOUT_SECONDS` weren't in the list, so values set in `docker-compose.override.yml` silently fell back to hardcoded defaults — the consumer always ran with `max_workers=1, poll_interval=5.0s, job_timeout=1200s`.
- **The convention.** Any env var the cron/consumer needs from `docker-compose` must use the `AGENTO_*` prefix. Five offending vars were renamed: `AGENTO_CONSUMER_MAX_WORKERS`, `AGENTO_CONSUMER_POLL_INTERVAL`, `AGENTO_JOB_TIMEOUT_SECONDS`, plus `AGENTO_AGENT_USAGE_WINDOW_HOURS` and `AGENTO_AGENT_ROTATION_INTERVAL_HOURS` (the latter two were surfaced by the regression guard — `AGENT_` doesn't match `AGENTO_`). Externally-conventional vars stay as-is (`MYSQL_*` for the driver, `TZ` for libc, `CONFIG__*` for the public config-fallback contract, `PYTHONPATH`, `PROVIDER`, `DISABLE_LLM`).
- **No backwards-compat aliases.** The old names never reached the consumer in production (that *is* the bug), so nobody is relying on them working — there's no behavior to preserve. Operators upgrading past this release who had the old names set in their compose override should rename them.
- **Regression test pins the contract.** `tests/unit/framework/test_entrypoint_env_whitelist.py` reads the regex out of `entrypoint.sh` and walks every `from_env()` classmethod under `src/agento/framework/` (via AST), collecting each literal var name passed to `os.environ.get(...)`; mismatches fail CI with a clear message. Stops the next framework knob from quietly drifting away from the whitelist — and surfaced the latent `AGENT_*` bug in `agent_manager/config.py` the moment the guard was broadened past `consumer_config.py`.
- **Alternatives considered.** (a) Extend the regex with `CONSUMER_|JOB_TIMEOUT_SECONDS=`: rejected — every new knob would need an entrypoint edit, and the bug class returns. (b) Drop the whitelist and pass everything: rejected — `source $ENV_FILE` breaks on values with quotes/newlines (some `CONFIG__*` values do) and would clobber `PATH`/`HOME`/`SHELL`. (c) Rename `MYSQL_*`/`CONFIG__*`/`TZ` to `AGENTO_*` too: rejected — those are externally-mandated conventions; renaming would break drivers, libc, and the public config contract.
- **Doc.** [docs/architecture/cron-env-contract.md](docs/architecture/cron-env-contract.md) explains the contract end-to-end and lists the migration for operators.

---

## 2026-04-23 — Token pool per provider, LRU selection

- **Dropped `oauth_token.is_primary`.** The sticky "global primary per provider" flag made a single token carry all traffic until manually rotated; a second license sat idle. Multi-license accounts (which are the common case for paid subscriptions) only benefited after the operator ran `token:set`, and even then the sticky winner kept being picked. The flag conflated two concepts — "preferred" and "active" — and couldn't express per-agent_view preferences either.
- **Added `status`, `error_msg`, `expires_at`, `used_at` to `oauth_token`.** `status` (enum `ok|error`) is flipped to `error` automatically when the runner reports an auth failure (Claude's `AuthenticationError` phrases; new Codex stderr patterns). `error_msg` stores the reason for the operator. `expires_at` is pulled from the credentials payload on `token:register` / `token:refresh` so expiry filtering happens in SQL without decrypting every row. `used_at` is the bump timestamp for LRU selection.
- **`select_token(provider)` replaces the rotator.** `SELECT ... ORDER BY used_at IS NULL DESC, used_at ASC LIMIT 1 FOR UPDATE` claims the least-recently-used healthy token, then stamps `used_at = UTC_TIMESTAMP()`; the in-line commit makes the bump visible before the runner executes. Why delete `rotator.py` entirely: selection *is* rotation now — the pool fans out naturally without a separate nightly job. **(Correction — see 2026-07-30 entry above:** this originally used `FOR UPDATE SKIP LOCKED` and claimed it prevented two concurrent workers from picking the same row; `SKIP LOCKED` over the filesorted pool scan actually double-claimed, so the claim now uses a blocking `FOR UPDATE`.)
- **Required `agent_view/provider`; no more primary-token fallback.** Consumer raises with an actionable message when `agent_view/provider` is unset. The fallback ("infer provider from whichever token happens to be primary") hid misconfigurations and made agent_view bindings non-authoritative. Operators must now explicitly bind provider per agent_view / workspace / global — which matches every other scoped config in the framework.
- **Auto-detect auth failures → `status='error'` + `TokenAuthFailedEvent`.** When the runner raises `AuthenticationError`, the consumer marks the offending token and dispatches an event for observers. The job still flows through the existing retry pipeline; the next attempt picks a different healthy token via LRU. Dead-letter only when no healthy token remains or retries are exhausted.
- **New CLI: `token:mark-error <id> "<msg>"`, `token:reset <id>`.** Manual levers for operators who want to quarantine or recover a token without re-authenticating. Removed `token:set` (and `rotate`) — they have no meaning under LRU.
- **Alternatives considered.** (a) Keep `is_primary` as a "must-use-first" hint and add LRU as tiebreaker: rejected — still leaves the sticky-preference muddle, just reordered. (b) Per-agent_view token binding table: deferred — buys fine-grained control but costs a new table, a UI surface, and a migration for something no one asked for yet. The per-provider pool handles the real use case (multiple licenses on one account).

---

## 2026-03-31 — UTC-everywhere for timestamps, scoped timezone config

- **All Python datetime calls use `datetime.now(timezone.utc)`, never naive `datetime.now()`.** Bug: container TZ (`Europe/Warsaw`, UTC+2) caused `scheduled_after` on the retry path to be stored 2h ahead of MySQL `NOW()` (UTC). Retries fired late by the timezone offset. Root cause: Python `datetime.now()` returns container-local time, but MySQL TIMESTAMP columns and `NOW()` operate in the server's session timezone (UTC by default).
- **MySQL session pinned to UTC via `init_command="SET time_zone = '+00:00'"`.** Every PyMySQL connection now explicitly sets the session timezone. This makes `NOW()`, `CURRENT_TIMESTAMP`, and parameter interpretation all UTC — regardless of MySQL server config or container TZ. Belt-and-suspenders with the Python fix: even if someone adds a naive datetime, MySQL interprets it as UTC.
- **`core/timezone` scoped config** (IANA timezone string, default `"UTC"`). Lives in the `core` module (`system.json` + `config.json`). Supports per-agent_view / per-workspace / global override via the standard 3-level fallback. Purpose: when code needs to reason in local time (idempotency key bucketing, future display/reporting), it reads the configured timezone rather than relying on container TZ. The `get_timezone()` helper in `config_resolver.py` resolves the value and returns a `ZoneInfo` instance.
- **Why not a `general` module (Magento convention)?** Magento groups locale under `general/locale/timezone`. We chose `core/timezone` because the `core` module already exists and owns framework-level settings. Adding a `general` module for a single field is premature. Can be moved later if `general` gains more fields.
- **Docker TZ env var unchanged.** After the fix, `TZ=Europe/Warsaw` in docker-compose only affects container-level concerns (cron daemon scheduling, log timestamps). All DB-facing code is timezone-independent.
- **Idempotency key bucketing stays UTC for now.** `build_idempotency_key()` uses `datetime.now(timezone.utc)` which is correct and consistent. Timezone-aware bucketing (so "9am Warsaw" cron keys align with configured timezone) deferred until the channel has access to scoped config at publish time.

---

## 2026-03-30 — Unified CLI and two installation paths for beta

- **Python CLI replaces bash wrapper.** The `bin/agento` bash script (821 lines) delegated host-side commands and proxied to Docker for runtime commands. This made `uv tool install agento` useless. Now all commands live in the Python package (`src/agento/framework/cli/` subpackage). `bin/agento` is a thin `exec uv run agento "$@"` wrapper, kept for backward compat.
- **CLI subpackage architecture.** `cli.py` (920 lines) split into `cli/__init__.py` (dispatch), `cli/runtime.py`, `cli/token.py`, `cli/config.py`, `cli/module.py` plus new standalone commands: `cli/doctor.py`, `cli/init.py`, `cli/compose.py`. Two-tier design: standalone commands (doctor, init, up/down) skip `bootstrap()` and heavy imports; runtime commands (consumer, config, token) require DB.
- **Single installation path:** Docker Compose (`agento init` → `agento up`). Includes MySQL in Compose. Zero external deps beyond Docker.
- **Deferred: GHCR images, PyPI publishing.** Beta is not the right time to add release infrastructure. Contracts still stabilizing (Phase 9.5 runtime, upcoming API/admin/broker). Pre-built images add tagging, compatibility, rollback, and pipeline maintenance overhead with little beta-stage payoff.
- **Golden path:** `uv tool install agento → agento init → agento up → agento setup:upgrade`.

---

## 2026-03-25 — Crypt module: adapter pattern for encryption backends

- **Encryptor protocol + get/set_encryptor accessor** in `framework/encryptor.py`. Callers use `get_encryptor().encrypt(value)` instead of importing `crypto.encrypt` directly. Why: the flat utility has no extension point — swapping to vault/KMS later would mean rewriting all callers.
- **AesCbcBackend as default** — wraps existing `crypto.py` (AES-256-CBC, `AGENTO_ENCRYPTION_KEY` env var). Zero behavioral change; purely structural refactor.
- **Fallback to crypto.py** when no backend is registered (tests, scripts that don't boot the module system). Backward compatible.
- **Node.js `crypto.js` unchanged** — toolbox only decrypts. Backend selection happens on the Python side (config:set writes encrypted values). Vault backend for JS is out of scope until needed.
- **Deferred: key rotation, vault adapters, config-driven backend selection.** The adapter pattern makes these additive changes.

---

## 2026-03-24 — Concurrent worker pool with per-run isolation (Phase 9.5)

- **ThreadPoolExecutor, not subprocess pool.** Threads are lightweight coordinators; the actual work runs in CLI subprocesses (Claude Code / Codex). Isolation comes from per-run directories, not process-level separation. Simpler shutdown semantics than subprocess supervision.
- **Per-run directory** `{AGENTO_WORKSPACE_DIR}/{workspace}/{agent_view}/runs/{job_id}/`: each job gets freshly generated `.claude.json`, `.mcp.json`, `.codex/config.toml`, `AGENTS.md`, `SOUL.md`. Eliminates the shared `.claude.json` corruption that forced `concurrency=1`. Directory was cleaned up after job completion at the time of this decision; run dirs are **retained** now (see ROADMAP “GC of old runtime dirs”).
- **`job.priority`** 0-100 (default 50), stamped at publish time from scoped config path `agent_view/scheduling/priority`. Dequeue uses `ORDER BY priority DESC, created_at ASC`. Changing config does not retroactively affect queued jobs — consistent with Jira's approach to sprint priorities.
- **`AGENTO_CONSUMER_MAX_WORKERS`** env var (default 10, per-run isolation makes it safe). Originally `CONSUMER_MAX_WORKERS`; renamed in 2026-05 (see [Cron container env prefix convention](#2026-05-14--agento_-prefix-for-cron-container-env-vars) below) because the entrypoint's whitelist dropped non-`AGENTO_*` framework knobs.
- **`agent_view_worker.py` deprecated** — the subprocess-per-agent_view model from Phase 9 is replaced by generic worker slots in the consumer's thread pool.

---

## 2026-03-24 — Deterministic ingress routing (Phase 10)

- **Router protocol + registry** — same extensibility pattern as channels, workflows, and runners. Modules declare routers in `di.json` with an `order` field.
- **All routers run, first match wins** — not short-circuit. Running all detects ambiguity (multiple routers claim the same identity). Ambiguity is logged + evented but the first match (by order) still wins. Why: debugging routing issues requires seeing what all routers think, not just the winner.
- **IdentityRouter as default** (`ingress_identity` table): maps `(identity_type, identity_value)` → `agent_view_id`. Simple, explicit, managed via `ingress:bind` CLI. No ML/semantic routing in MVP.
- **Routing at publish time** — `agent_view_id` is stamped on the job when published, not re-evaluated per execution attempt. Why: routing rules may change between attempts, and a job should stick to its resolved profile for consistency. Also avoids DB calls during the hot execution path.

---

## 2026-03-24 — Per-agent_view instruction files via observer (agent_view module)

- **Observer on `agento_agent_view_run_started`** (now `agent_view_run_start_before`) writes `AGENTS.md`, `SOUL.md`, and `CLAUDE.md` into the run directory. Why observer, not inline in consumer: Magento spirit — modules extend framework behavior via events. Keeps the consumer lean.
- **Content from `core_config_data`** with scoped fallback: `agent_view/instructions/agents_md` and `agent_view/instructions/soul_md`. Follows the same `agent_view/*` config path convention as `agent_view/model`, `agent_view/mcp/servers`, etc.
- **Fallback to workspace file on disk** if no DB value exists. This preserves backward compatibility — existing deployments with `workspace/AGENTS.md` keep working without DB config.

---

## 2026-03-23 — Config fallback simplified to 3 levels

- **Removed field schema defaults** (the 4th fallback level from `system.json` / `module.json` `"default"` keys).
- **3-level fallback**: ENV → DB → `config.json`. Default values live in `config.json` only.
- **Why**: Two places for defaults (schema + config.json) caused confusion and duplication. Every schema default was already mirrored in config.json. Single source of truth is simpler.
- **system.json retains field type/label**: still used for type coercion, encryption detection, and UI. Just no `"default"` key.
- **Migration**: Any `"default"` in schema that wasn't in config.json must be moved there first.

---

## 2026-03-20 — Toolbox JS into modules

- **Toolbox framework at `src/agento/toolbox/`**: peer to `src/agento/framework/` and `src/agento/modules/`. Contains server, config-loader, shared libs, and adapter registry.
- **Module-specific JS in `<module>/toolbox/`**: mirrors `<module>/src/` for Python. Jira MCP tools and REST routes live in `src/agento/modules/jira/toolbox/`. One module = complete package (Python + JS).
- **Core module for generic tools**: `src/agento/modules/core/` provides email, schedule, browser — framework services shipped as a module, like Magento's `Magento_Core`. Keeps toolbox framework lean (only server + adapters).
- **Convention-based discovery** over `di.json` declaration: any `.js` file in `toolbox/` is auto-discovered and must export `register(server, context)`. Simpler for module authors. Explicit is better, but the directory convention is explicit enough — you opt-in by creating the file.
- **Context injection** (`{ log, db, playwright, app }`): module JS tools receive framework utilities via function parameter, not global imports. Makes tools testable in isolation, decouples from file paths.
- **Single `package.json`** in `src/agento/toolbox/`: all JS shares one dependency set. Module JS files use framework-provided libraries. Splitting per module would be premature complexity.
- **`/workspace/tmp` mounted as single volume**: modules create subdirs at runtime (`jira/`, `screenshots/`). Not hardcoded per-module mounts.
- **Adapter registry** (`adapters/index.js`): extracted from old `tools/index.js`. Config-driven tools (mysql, mssql, opensearch) handled separately from module JS tools.

---

## 2026-03-18 — Module system (Phase 0)

- **Magento model**: one module = complete package (channel + workflows + tools + config). Not split by type.
- **Core vs user modules**: core in `src/agento/modules/` (git-tracked), user in `app/code/` (gitignored). User can override core.
- **`module.json` as single manifest**: declares everything a module provides. No multiple XML files like Magento.
- **`importlib` + `sys.path` for loading**: dotted paths in `module.json` relative to module `src/`. No `__init__.py` required in module root.
- **`entry_points["agento.modules"]`** for pip-installable third-party modules (same mechanism as pytest plugins).
- **`BlankWorkflow` in framework, not a module**: utility/testing workflow not tied to any integration.
- **Lazy fallback in registries**: old hardcoded behavior if bootstrap hasn't run (test isolation). Remove once all consumers use bootstrap.
- **Standard PyPA `src/` layout** at repo root (not nested under `docker/`) to enable `pip install agento`.

---

## 2026-03-05 — Agent runner (agent_manager)

- **Runner ABC shared by Claude and Codex**: common interface, replay support, e2e tests. Not two separate unrelated runners.
- **20-minute subprocess timeout**: agents have variable duration, but unbounded is too risky. 20 min covers longest observed tasks.
- **No timeout on ClaudeRunner for job execution**: agent tasks can legitimately run 30s–10min. Premature kill leaves Jira in inconsistent state. Timeout enforcement deferred.

## Per-job harness/model: no new columns, resolved at claim (2026-10-14)

`job.agent_type`/`provider`/`model` already existed as finalize-only output. Reusing them
as input + resolved state needs no migration, and it makes the row describe the run from
its first moment instead of only on SUCCESS.

Resolution happens at the top of `_run_job`, not inside `_try_dequeue`: that function
rolls back and returns `None` on any exception, so an unknown pinned harness there would
leave the job TODO and re-claimed forever, with no `error_class` ever written.

The snapshot marker is `job.provider`, not `attempt`. Provider is derived and no caller
can set it, and the claim writes all three columns in one statement — so a non-NULL
provider is, by construction, evidence of a complete committed runtime. `attempt` is not:
a job can die between the claim and the write, and `job:set-runtime` can edit a retried
TODO job.


## Jira hand-back returns the issue to To Do (2026-10-19)

When the agent asks a question, the Jira prompt now tells it to move the issue back to the
first `jira/todo_statuses` value before it assigns the issue to the reporter. After the
reporter answers and assigns the issue back, TODO discovery finds it again (issue #66).

We did not add "In Progress" to the discovery JQL. That would also pick up issues the agent
is working on now, and issues a human left In Progress; every agent comment changes
`updated`, which is the TODO idempotency key, so it would publish extra jobs.

The agent now makes that To Do transition itself, so `_todo_requester` ignores a status
change by the agent's own account and falls back to the reporter
(`fallback_reason: status_change_by_agent`).

## Release e2e on a self-hosted runner, credentials only in its stack (2026-10-18)

The release e2e job runs on a self-hosted runner, not on a GitHub-hosted one. OAuth
subscription refresh tokens are single-use: every refresh rotates them. A GitHub secret
cannot follow that rotation unless the workflow holds a PAT that can write secrets, and
that PAT in a public repo is a worse risk than the runner. So the credentials live in a
persistent stack's DB, and GitHub holds no LLM secret (zero trust).

The stack is the owner's long-lived test deployment (agento-mklauza on cyber1), not a
dedicated clone: it already holds logged-in credentials and built agent_views. It is a PyPI
layout, so the job installs the built wheel into it (`bin/upgrade.sh`) and points the e2e
tests at it with `AGENTO_E2E_PROJECT_ROOT`. That proves the exact artifact `publish`
uploads. A failed run leaves the stack on the candidate so the owner can inspect it.

A skipped e2e test fails the job: the tests skip themselves when a credential is missing,
and a green run with every test skipped would publish an untested release. See
docs/deployment/release-e2e.md.

---

## 2026-03-05 — Mention publisher (jira-mention)

- **Comment-level idempotency key** (`jira:mention:{issue_key}:{comment_id}`), not time-windowed — same mention never processed twice.
- **New toolbox REST endpoint** (`POST /api/jira/issue/comments`): Python code can't use MCP tools directly, needed a REST bridge.
- **Static `accountId` in config** (`jira_assignee_account_id`): dynamic lookup via `/myself` is unnecessary complexity for a rarely-changing value.
- **JQL `comment ~ "{accountId}"`**: `text ~ email` returns 0 results (email not indexed from `[~accountid:...]` markup). Jira indexes the raw accountId string from comment bodies.
- **Reuses `TodoWorkflow`**, no mention-specific workflow needed.

---

## 2026-02-24 — Jira image attachments

- **API v2 over v3** for issue fetching: v3 returns ADF JSON (no direct UUID→attachment mapping). v2 returns wiki markup with `!filename!` directly matching attachment filenames.
- **Download to disk, not base64 in MCP response**: keeps every `jira_get_issue` response lightweight; agent reads images on demand.
- **Shared volume mount** (`../workspace/tmp/jira`): toolbox writes, sandbox reads at same path.
- **Limits: 10 images × 5 MB**: prevents runaway downloads.

---

## 2026-02-22 — Publisher-consumer job queue

- **MySQL `SELECT FOR UPDATE SKIP LOCKED`** over Redis/Celery/Kafka: ~50 jobs/day, 2 workers — no external queue infra needed.
- **PyMySQL over mysql-connector-python**: pure Python, no C extension build in Docker (base image is `node:22-slim`).
- **Consumer in same container as cron**: simpler than a separate service. `wait -n` provides fail-fast if either process dies.
- **Retry via row mutation** (`TODO` + future `scheduled_after`), no separate `RETRYING` status. Backoff: 1m, 5m, 30m.
- **`INSERT IGNORE` on unique key** for idempotency. Time-windowed keys (e.g., `jira:cron:AI-123:20260220_0800`) prevent duplicate jobs from double-fired cron.
  - *Superseded 2026-08-18:* job dedupe is SELECT-then-INSERT (see 2026-08-18 Job dedupe, AG-22).
- **`source` column** (`'jira'`, `'email'`, …) for future multi-publisher extensibility.
- **JSON structured logs for consumer only**: publisher/sync are short-lived, JSON adds noise there.

---

## 2026-02-19 — Python port (bash → Python)

- **httpx over requests**: native async for future migration, `respx` for clean mocking.
- **Dataclasses over Pydantic**: simple models (<10 fields) from a trusted internal API. Pydantic is 5 MB+ of unneeded validation.
- **Single CLI with subcommands** (`sync`, `exec:cron`, `exec:todo`, `task-list`) instead of 4 bash scripts.
- **Code baked into Docker image** (COPY, not volume mount): venv must be in image. Trade-off: requires rebuild after code changes.
  - *Superseded:* code now comes in through a read-only bind mount of the project `.venv` (AGENTS.md, Code via volume mounts).
- **Toolbox REST API is the only Jira interface**: cron container has no Jira credentials. All mutations go through Claude CLI via MCP.
