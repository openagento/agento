# user:*

Manage panel users. The commands call the same functions as the web admin API
(`src/agento/framework/access/accounts.py`). An operator at the CLI needs no panel session and
no actor check.

| Command | Effect |
|---|---|
| `user:create <username> [--role CODE]` | Create a user. The username is an e-mail address. A plain name still works, with a warning: the jobs of a plain name never link to the user by e-mail, only through `user:map`. Without `--role`, choose a role from the `role` table with the arrow keys. |
| `user:list` | List users with role and state. A username that is not an e-mail address is marked `(not an email)`. |
| `user:set-role <username> <role>` | Change the role. Ends every session and launch of that user. |
| `user:deactivate <username>` | Stop the user from signing in. Ends every session and launch of that user. |
| `user:activate <username>` | Let the user sign in again. |
| `user:password <username>` | Set a new password. Ends every session and miniapp launch of that user and every open reset or invite link. |
| `user:rename <old> <new>` | Change the login. The new login is one e-mail address. Ends every session and miniapp launch of that user and every open reset or invite link. Jobs of the old address unlink and jobs of the new one link. |
| `user:map <username> <requester_key>` | Map a channel requester key (`job.requester_key`, e.g. `jira:<accountId>`) to the user. Prints how many jobs it linked. A key maps to one user (`IDENTITY_TAKEN`). |
| `user:unmap <username> <requester_key>` | Remove the mapping. Its jobs fall back to the e-mail rule. Prints how many jobs moved. |
| `user:link-requesters (--days N \| --user U \| --pending) [--dry-run]` | Run the link rule again over past jobs of every agent_view: the last N days, all jobs of one user (an id or a username; the id of a deleted user clears its links), or the queued repairs (`--pending`, the `identity_relink` cron job, every minute). A `--days` run ends at the last job that exists when it starts; it waits for a publish still open at that moment, so one run after you turn the flag on also links the jobs published then. Jobs published later read the flag themselves. It commits in batches (at most 500 jobs, and for `--days` at most 10 000 job ids, each a batch), so other identity changes wait for one batch only. One line per source: `linked`, `unlinked`, `unchanged`. |

Shortcuts: `us:cr`, `us:li`, `us:sr`, `us:de`, `us:ac`, `us:pa`, `us:re`, `us:ma`, `us:un`, `us:lr`.

## Requester links

A job records who asked for it (`job.requester_*`). With `agent_view/identity/link_requesters` on, a job
also links to a panel user (`job.requester_user_id`), and that user reads the channel conversation in the panel.
The rule: a mapping (`user:map`, or the user's **Channels** tab in the panel) wins; else a requester e-mail
that the channel verified (trust `account` or `domain`) equal to a username. A `claimed` e-mail never links.
A panel job (`user:<id>`) always records its user, and grants no read through it. Mapping is admin only.

Only admin creates an account with a password. A role with `admin.users.create` but not admin creates an
account with no password, which nobody can use until an admin sets one: to onboard a person, such a role
uses **Invite** (`admin.users.invite`), so the mailbox owner accepts. **Before you turn the flag on**, check
the user list (`user:list`): before this release a role with `admin.users.create` could create an account with
a password for any e-mail address, and with the flag on that account reads that address's conversations.
Deactivate or rename an account you do not trust.

Every identity change (map, unmap, rename, create, invite, revoke) relinks the jobs it touches. If that
relink fails, the change still holds, a WARNING `identity relink failed` is logged, and the cron job
`identity_relink` (`user:link-requesters --pending`) finishes it: it starts 60 seconds after the change (or
5 minutes after a failed try) and does up to 20 batches of 500 jobs a run, so a long job history needs
several runs. A relink commits each batch on its own; the count the change reports covers the batches that
committed. After you turn the flag
on for a view, run `user:link-requesters --days N` once for the history. See
[identity.md](../config/identity.md).

A username is lower case and matches `^[a-z0-9][a-z0-9._@+-]{0,190}$`: an e-mail address, or an older plain
name such as `admin`. An older name can sign in and change its password, but it has no password reset and no
invitation until `user:rename`, or an admin on the panel's Edit user page, gives it an e-mail address.
An admin renames another user in the panel too, confirmed with their own password (DECISIONS.md D-ACCOUNT-6).

`user:set-role` and `user:deactivate` refuse to remove the last active administrator who has a password
(`LAST_ADMIN`). A password has 12 to 1024 characters. A role is
any code in the `role` table (`role:list`, [role.md](role.md)); an unknown code is refused.

A new user gets the instance language of the panel (`admin/locale/language`) as the account
language. The user changes it on the profile page of the panel (the user name in the header); there is no CLI command for it
([i18n.md](../development/i18n.md#languages)).

## Passwords never come from argv

`user:create` and `user:password` have no password argument. On a terminal they ask twice with
`getpass`. Otherwise they read stdin to its end (trailing newlines are removed):

```bash
bin/agento user:create admin@example.com --role admin
bin/agento user:password admin@example.com < /run/secrets/admin-password   # a mode-0600 file
```

Passwords are stored as scrypt hashes (`N=16384, r=8, p=1`). A user created by the admin API
with no password cannot sign in until `user:password` sets one.

See also [role.md](role.md), [grant.md](grant.md) and [../deployment/panel.md](../deployment/panel.md).
