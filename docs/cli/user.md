# user:*

Manage panel users. The commands call the same functions as the web admin API
(`src/agento/framework/access/accounts.py`). An operator at the CLI needs no panel session and
no actor check.

| Command | Effect |
|---|---|
| `user:create <username> [--role CODE]` | Create a user. Without `--role`, choose a role from the `role` table with the arrow keys. |
| `user:list` | List users with role and state. |
| `user:set-role <username> <role>` | Change the role. Ends every session and launch of that user. |
| `user:deactivate <username>` | Stop the user from signing in. Ends every session and launch of that user. |
| `user:activate <username>` | Let the user sign in again. |
| `user:password <username>` | Set a new password. Ends every session and miniapp launch of that user and every open reset or invite link. |
| `user:rename <old> <new>` | Change the login. The new login is one e-mail address. Ends every session and miniapp launch of that user and every open reset or invite link. |

Shortcuts: `us:cr`, `us:li`, `us:sr`, `us:de`, `us:ac`, `us:pa`, `us:re`.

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
bin/agento user:create admin --role admin
bin/agento user:password admin < /run/secrets/admin-password   # a mode-0600 file
```

Passwords are stored as scrypt hashes (`N=16384, r=8, p=1`). A user created by the admin API
with no password cannot sign in until `user:password` sets one.

See also [role.md](role.md), [grant.md](grant.md) and [../deployment/panel.md](../deployment/panel.md).
