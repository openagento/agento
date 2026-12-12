# mail:preview

Print an account mail (invitation or password reset) as the panel would send it, with a fake link.

```bash
bin/agento mail:preview <invite|reset> [--locale TAG] [--format html|text|eml] [--base https://…]
```

Shortcut: `ma:pr`.

| Flag | Meaning |
|---|---|
| `--locale TAG` | the language, for example `pl`. An unknown tag gives English. Default: English |
| `--format html` | the HTML part (default). A declared logo is inlined as a `data:` image, so a browser shows it. When the page with the logo inlined is larger than 512 KiB, the command stops with an error: use `--format eml` |
| `--format text` | the plain-text part |
| `--format eml` | the whole MIME message, with the logo as `cid:` — open it in a mail client |
| `--base https://…` | the panel address in the fake link. Default `https://panel.example.com` |

The link is `<base>/<kind>#PREVIEW-NOT-A-TOKEN` and the recipient is `you@example.com`. The
command uses the enabled modules' layout and words (`app/code/` included), opens no database,
issues no token and sends nothing. It runs in the `cron` container without `bootstrap()`.

```bash
bin/agento mail:preview invite --locale pl > invite.html
bin/agento mail:preview reset --format eml > reset.eml
```

See [account-mail.md](../development/account-mail.md) to brand the mails.
