# Account management: password, reset, invite, profile, mass role

Status: plan (agreed in a grilling session, 2026-12-03). No code yet.

## Scope

In: the Goal list below. Out (follow-ups, ROADMAP.md): change of e-mail in the panel, 2FA, self sign-up, mail outbox/queue with retry, SSO. Rule IDs name the rule each decision answers.

## Verified facts (PLN-1, base `6129b30e`)

- `emailer.send_alert` uses `smtplib.SMTP`, STARTTLS only if `cfg.tls` (`modules/app_monitor/src/emailer.py:34`).
- `update_user` locks actor and target, applies `_admin_only` when the current or requested role is admin, revokes sessions on role, deactivate or password change (`framework/access/accounts.py:221-250`). `set_password` is `update_user(password=…)` and commits its own transaction.
- The listener limiter runs first in `gate()` (`web/server.py:138-160`); private buckets (session, launch) are counted for every request; the address bucket counts failures only.
- `POST /api/admin/users` accepts `password` (`web/api.py:363`); `PATCH` accepts `role`, `is_active`, `password` (`web/api.py:376`).
- ASSUMPTION (spike in step 0 before step 2): no consumer outside `accounts.py` and `api.py:145` parses `username`; anonymous routes can be added next to login with the existing stranger/limiter guards; the panel router keeps the fragment until read; the toolbox e-mail tool reads `core/smtp_*` with the same keys.

## Goal

1. Change own password (like Magento).
2. Recover password by e-mail (like Magento).
3. Change language on a profile page, not in a popup.
4. Admin: invite a user by e-mail. The link sets a password, then the user is signed in.
   Mass action on users: set role.

## Decisions

- **Login = e-mail.** `user.username` is the e-mail (lowercase, max 191). No `email` column.
  Accounts with no `@` (for example `admin`) still sign in and change password.
  They have no reset and no invite until CLI `user:rename`. The panel cannot rename or change an e-mail.
- **Password policy:** 12–1024 chars (existing). One validator for change, reset, invite.
  Change needs the current password. A password **change** revokes all *other* sessions (the current one stays); a **reset** revokes all sessions (see Reset).
- **Admin never knows a password.** Admin only sends a reset link. The panel never sends `password`.
  `password` on `PATCH` and `POST /api/admin/users` is a deprecated field kept one release (CODE-5; ROADMAP.md
  removal entry; owner flag: the owner may remove it at once). CLI `user:password` stays (bootstrap, no SMTP).
- **Reset:** same answer for any address (no enumeration). Token: 256-bit, SHA-256 in DB,
  1 h, single use, a new token kills the old one. Limit 5/h per address and per IP. The client address comes from `proxy`, which sets `X-Agento-Client-Ip` from the connection address and sends it with the existing static proxy secret; `web` trusts it only with that secret, so a forged header changes nothing (test: two clients, two buckets; forged header, no effect). The request route only checks the limiter and puts the address in a bounded
  queue (100; full → same answer, dropped, logged). Lookup, token write and mail run in the worker, so an existing
  and a missing address take the same path. Wrong-token failures of confirm and accept count per client IP.
  After reset: all sessions revoked, no auto sign-in.
- **Invite:** TTL 7 days. New column `user.invited_at` (schema migration) is the persisted invite provenance: set only by invite. Resend, revoke and accept need `invited_at IS NOT NULL AND password_hash IS NULL`, so a pre-existing account with no password (the create route) is never invited or deleted by them. Reset needs `password_hash IS NOT NULL`. Issue and redeem of reset and invite tokens also need `is_active = 1` (checked under the user lock, SEC-7); deactivation kills outstanding tokens. Status "invited" is derived from that pair (pending account);
  "expired" is shown when no open invite token exists. Resend and revoke work in both. Actions: resend (new token), revoke (delete the user; only invited).
  After the user sets the password: auto sign-in.
- **Token in the URL fragment** (`<public_url>/reset#<token>`, `<public_url>/invite#<token>` (the panel router is a browser router, so the path is the page and only the token is the fragment)). SEC-10 says no one-time code in a URL, and an
  e-mail link must carry one; so this is a **recorded exception** (DECISIONS.md entry, flagged for the owner).
  Prerequisite before any code of this flow: the owner approves the exception in DECISIONS.md and it is listed in `docs/architecture/zero-trust.md`. `core/public_url` must be an `https://` URL equal to the trusted panel origin (`AGENTO_PANEL_HOST`); otherwise no account mail is sent (`mail_not_configured`). A fragment is never sent to `web`, `proxy`, logs or `Referer`. The page reads it into memory and calls
  `history.replaceState` **on load**, before any form shows; the token goes only in the POST body.
- **Mass action:** only **Set role** (replace). A user has one role, so "add" has no meaning.
  Refuse: last admin, self. One invariant `_ensure_admin_remains` (locks the rows in **one ascending-id order**: actor, target and all admin rows in a single `SELECT … ORDER BY id FOR UPDATE`, for PATCH, bulk and CLI alike, so two admins cannot deadlock; counts only active admins with `password_hash IS NOT NULL`, so a pending admin never counts) is used by bulk role,
  `PATCH` role and `is_active`, and the CLI. At most 200 ids per request. Result per id: changed or skipped with a code.
- **SMTP moves to core.** `core/smtp_host|port|user|pass|from|reply_to` already exist (toolbox
  e-mail tool). Add `core/public_url`. Port 465 is implicit TLS, else STARTTLS. `framework/mail` sends over a certificate-verified TLS channel (default SSL context) and fails closed if the relay offers none (SEC-9); the one transport policy, with its single legacy-alert exception, is in Relay selection below, and `alerts/smtp_tls=false` never permits account mail over plaintext. The
  toolbox keeps its own sender. `app_monitor/alerts/smtp_*` become a **deprecated fallback** for one release (CODE-5; ROADMAP.md removal
  entry): alerts use `core/smtp_*`, else the legacy values. Keep `alerts/email_to`.
  **No migration, no copy (SEC-9, MOD-3).** The toolbox `email_send` tool reads `core/smtp_*` at any later time, so a copied relay would reach it. `framework/mail` reads `core/smtp_*` first, else the legacy `app_monitor/alerts/smtp_*` values through `legacy_paths` declared in `system.json` (vendor-free: the framework reads the declaration and names no module). The legacy relay stays backend-only; an operator who wants the toolbox to use a relay sets `core/smtp_*` on purpose. Nothing is deleted. ROADMAP.md: remove the legacy paths and `legacy_paths`.
- **No SMTP:** fail closed. Invite returns `mail_not_configured`. The anonymous `GET /api/panel/bootstrap` (api.py:249) carries
  `can_reset` (the sign-in page needs it before any submit); the "Forgot password" link is hidden when false.
- **Password change (SEC-7):** `change_password` takes the user row lock first, then verifies the current password and that the requesting session belongs to the locked account, has `revoked_at IS NULL` and is not expired (logout takes the same lock; test a change racing logout), then writes and revokes the other sessions, all in one transaction; test a change racing a reset.
- **Client address (SEC-12):** verifying `X-Agento-Client-Ip` is separate from `_proxy_trusted` (no authentication exemption). `confirm` and `accept` always count as authentication attempts, with or without a session cookie: a rejected token increments the client-address bucket (test through the proxy path, both cases).
- **Relay selection (CFG-1):** `framework/mail` picks **one complete relay**: if `core/smtp_host` is set, every field comes from `core/smtp_*` (shipped port 587 included); else every field comes from the legacy `alerts/smtp_*`. Transport policy (the only one): alerts from the legacy relay keep honouring `alerts/smtp_tls`; the core relay and **all account mail** require verified TLS (`require_tls`), whatever `smtp_tls` says.
- **Authorization (SEC-7):** invite, resend, revoke, reset and bulk role run under the actor and target row locks and
  apply `_admin_only` when the target or the requested role is admin. Revoke needs `admin.users.invite`.
- **Admission (CODE-8):** invite, resend and admin reset **reserve** a mail slot (counting semaphore, 100) **before** the transaction, release it on rollback, and submit to it after commit; none free → refusal `mail_busy` (503), nothing stored. One cleanup contract: expired rows older than 30 days are deleted **globally** (`DELETE … LIMIT 100`, indexed on `expires_at`) by a separate statement **outside** the issue transaction, after commit, so cleanup never holds a lock inside an account transaction; invite provenance lives in `user.invited_at`, so purge never loses it.
- **Mail send:** in a bounded worker pool (2 threads) (no timing oracle on reset). A failure goes to the log only.
  Ceiling: a mail can be lost on restart; "Resend" is the fix. No outbox.
- **Audit from logs, no table.** One structured log line per event: `event`, `user_id`,
  `actor_user_id`. Events: `password_changed`, `password_reset_requested`,
  `password_reset_done`, `invite_sent`, `invite_revoked`, `invite_accepted`,
  `roles_bulk_assigned`. No e-mail, token, password or IP in logs (SEC-4, SEC-6).
- **Mail text** in i18n catalogs (`en`, `pl`), language = recipient `ui_locale`; for an invite,
  the language the admin picked, else `admin/locale/language`.

## Steps

### 0. Check (a spike before step 1)
Proxy spike (before the proxy work): on the shipped `caddy:2.11`, prove that `reverse_proxy` with `header_up X-Agento-Client-Ip {http.request.remote.host}` plus the existing static secret header reaches `web` per request, and that a caller-sent copy is stripped (`strip_identity`). Specify the transport from the result.
Also verify, with `file:line`, before step 1: `email.js` reads `core/smtp_*` (`modules/core/toolbox/email.js:72-81`) and the shipped defaults (`core/config.json:7`, port 587); `launches.redeem` and the session-create helper before step 2 designs the account transaction.
Grep for code that assumes the shape of `username` outside `accounts.py` and `api.py:145`
(ingress, outlook, `service:` subjects). Report surprises before step 3.

### 1. SMTP to core (own commit)
Placement: `framework/mail.py` (Python, trusted backend `web`+`cron`, the sender holds `core/smtp_*` as the toolbox e-mail tool does; deciding question: no tool credential, no agent call → backend). The toolbox e-mail tool keeps its own sender and the same keys.
- `framework/mail.py` from `modules/app_monitor/src/emailer.py` (stdlib smtplib, 10 s timeout, reads `core/smtp_*`).
- `app_monitor`: alerts send through `framework/mail`; `alerts/smtp_*` stay as the deprecated fallback (mark in
  `system.json`, README).
- No migration (see Decisions, SMTP). The legacy fallback is read in `framework/mail`; nothing is written.

- Add `core/public_url`. Keep the `smtp` tester.
- Docs: `docs/config/core-config-data.md`.

### 2. Backend (`framework/access/`, `web/api.py`)
Placement: account service and token store in `framework/access/` (backend, owner `core`: it is user state); routes in `web/api.py`; CLI in core; panel in `frontend/panel`; each by the rule: no tool credential, no agent → backend.
- New table `account_token` (`user_id` FK, `kind` reset|invite, `token_hash` unique, FK `ON DELETE CASCADE` (revoke deletes the pending user with its tokens; test with open and expired rows), index on `expires_at`,
  `expires_at`, `used_at`, `created_at`). Atomic single-use UPDATE, as `launches.redeem`. One transaction holds the user row lock for issue, resend, redeem and revoke: token consume + eligibility check + password hash + session revoke (+ session create on invite). `set_password` is split into a non-committing core. Every outstanding token dies on password change, CLI `user:password` and `user:rename`. Expired rows: the global purge in Decisions (Admission), not per user.
- `USERNAME_RE`: allow `@` and `+`, lowercase, max 191 (`accounts.py` ×3, `api.py:145`); the widened regex is a superset, so legacy names (`admin`) still sign in and change password; sign-in is tested with a legacy name and a new e-mail account. Invite, reset and rename also require **exactly one mailbox**: a strict `local@domain` check (no second `@`, no whitespace, no comma, no CR/LF, one dot-domain) before any mail; that validated string is the SMTP envelope address.
- Extension points (EVT-1): every transition below (password change/reset, invite issue/resend/revoke/accept, bulk role, rename, locale write unchanged) has **no event**: the audit is one log line, no observer consumes it yet; add an event class when a consumer needs one. The bulk line lists the affected `user_id`s.
- Functions: `change_password`, `request_reset`, `confirm_reset`, `invite`, `resend`, `revoke`,
  `accept_invite`, `bulk_set_role`. Reuse `set_password`, `_revoke_sessions`.
- Public routes (token in body): `POST /api/password-reset/request`,
  `POST /api/password-reset/confirm`, `POST /api/invitations/accept` (creates a session).
- `GET /api/admin/users` gains an additive `invite_status` field (`none`, `open`, `expired`), separate from `is_active` (a deactivated pending invite is `is_active=false` + `expired`, because deactivation kills its tokens; the UI disables resend until reactivation and still lets an authorized user revoke it; tested for inactive regular accounts and inactive pending invites), derived server-side in the one list query with a `LEFT JOIN`/`EXISTS` on open tokens (no per-user query, no token data in the answer).
- Session routes: `POST /api/profile/password` (`acl: self`),
  `POST /api/admin/users:invite`, `POST /api/admin/users/<id>/invite` (resend),
  `DELETE /api/admin/users/<id>` (invited only), `POST /api/admin/users/<id>/reset`,
  `POST /api/admin/users:set-role`.
- `acl.json`: `admin.users.invite`, use `admin.users.edit` for reset and set-role.
- DB rate limits (SEC-12), one bucket per route and key (address, IP, token hash).
- Every refusal has a `code` (I18N-1). Fail closed (SEC-9). Parameterized SQL (SEC-5).
- CLI: add `user:rename` shortcut `us:re` (revokes sessions and tokens; check host routing, document); `user:create` accepts the new username shape.

### 3. Frontend (`frontend/panel`)
- `routes/Profile.tsx` replaces `ProfileDialog.tsx`: two cards (language, password).
  `Shell` menu item `/profile`. Delete the dialog.
- Login: "Forgot password" link (by `can_reset` from the bootstrap); `/reset` and `/invite` are **public routes** beside `/login` in `router.tsx`, outside `requireSession`. Test: a fresh signed-out visit shows the link when mail is configured, and both mailed links open directly.
- `routes/Users.tsx`: "Invite" replaces the create form (no password field); status column;
  row icons with `title` (UI-7): resend, revoke, send reset; row selection plus a "Set role" bar with the result. The list refetches every 30 s (UI-8: an invite expires or is accepted outside the page) and after each local mutation.
- Catalogs `pl` and `en` + refusal codes (`frontend/catalog.test.ts`, `tests/unit/test_refusal_contract.py`).

### 4. Tests (red first, TST-1)
- Token: TTL, single use, a new token kills the old one.
- No enumeration: same answer for an existing and a missing address.
- Sessions revoked after change and after reset.
- Password policy; new `USERNAME_RE`.
- Last admin and self guards. `mail_not_configured`.
- Mail config: `core/smtp_*` wins, else legacy values; no copy is written, so the toolbox never gains the relay.
- Invite provenance: a legacy account with a null hash is untouched by resend, revoke and accept; reset cannot activate a pending invite; an expired invite is still resendable after its token rows are purged.
- Deactivated account: cannot consume a reset or invite token; deactivation kills tokens. Rejected confirm/accept tokens hit the client-IP bucket (with and without a session cookie; forged header ignored). Whole-relay selection (core host with legacy credentials never mixed). Mailbox validation (`a@@b.com`, CRLF). Lock order: concurrent self-updates by two admins do not deadlock.
- Last admin: a pending (null hash) admin does not count; the sole usable admin cannot demote or deactivate itself even with a pending admin.
- Mail slot admission: concurrent invite, resend and reset never commit without a slot.
- Current session kept on password change; invite sign-in; expired invite recovery; rename effects; language saved by the profile page through the existing locale endpoint; TLS required; admin-target authorization for delegated actors; concurrent redeem and last-admin race.
- Route shape guard (TST-2); fake SMTP honest double (TST-3).
- Frontend (vitest): `/reset` and `/invite` clear the fragment; bulk set role.

### 5. Docs (DOC-1, DOC-2)
- `docs/architecture/panel.md` (Admin screens, Languages, Rate limiting), `docs/modules/admin.md`,
  `docs/config/core-config-data.md`, `app_monitor` README, CLI docs (`user:rename`), `docs/architecture/zero-trust.md`, `SECURITY.md`, `AGENTS.md`, `docs/architecture/events.md` (no new event).
- `DECISIONS.md`: username = e-mail; SMTP in core; audit from logs; no e-mail edit in panel.

## Commit order
1 SMTP to core, 2 backend and tests, 3 frontend, 4 docs. Follow `GIT-WORKFLOW.md`.

## Risks
- Accounts with no `@` have no reset until `user:rename`.
- A mail from the background thread can be lost on restart (operator uses "Resend").
- Step 0 can find other code that depends on the shape of `username`.

## Settled

- Settled (the owner's request, 2026-12-03: "implement @docs/plans/2026-12-03-account-management.md", Goal items 1–4): change own password, recover by e-mail, language on a profile page, invite by e-mail with a mass "set role".
- Every other item in Decisions is a proposal from the grilling session; findings against it are valid.
- Open for the owner: the SEC-10 fragment exception; keeping `password` on the old admin routes for one release.
