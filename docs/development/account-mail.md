# Branded account e-mails

The panel sends two account e-mails: the **invitation** and the **password reset**. A project
gives them its own words, layout and logo from its own module in `app/code/`. It changes no
framework file, so the change stays after an `agento-core` upgrade.

## 1. The parts of a mail

Each mail is `multipart/alternative`:

- a **plain-text part**: the words of `mail.<kind>.body`, with the link on its own line. A mail
  client that shows only text shows this part;
- an **HTML part**: a **layout** filled with the words of the `mail.*` keys;
- optionally a **logo**: an image attached to the HTML part as `Content-ID: <logo>`.

`<kind>` is `invite` or `reset`. The link is `<core/public_url>/invite#<token>` or
`<core/public_url>/reset#<token>`. The token is only in the URL fragment
([DECISIONS.md](../../DECISIONS.md) D-ACCOUNT-4, D-MAIL-1).

## 2. Words, per language

The words are keys of the `panel` namespace. Change them with an `overrides` file
([i18n.md](i18n.md#i18njson)):

`app/code/acme_mail/i18n.json`:

```json
{"version": 1, "overrides": {"en": "i18n/override/en.json"}}
```

`app/code/acme_mail/i18n/override/en.json`:

```json
{"panel": {
  "mail.invite.subject": "Welcome to ACME Agents",
  "mail.invite.heading": "Welcome to ACME",
  "mail.footer": "ACME Ltd · 1 Main Street · help@acme.example"
}}
```

Add one file per language you change, for example `"pl": "i18n/override/pl.json"` with the same
shape. A language without a file keeps the shipped words.

| Key | Where it shows |
|---|---|
| `mail.<kind>.subject` | the subject |
| `mail.<kind>.body` | the plain-text part. It must hold `{link}` once, on a line of its own |
| `mail.<kind>.preheader` | the hidden line that inboxes show after the subject |
| `mail.<kind>.heading` | the title |
| `mail.<kind>.intro` | the first paragraph |
| `mail.<kind>.button` | the button label |
| `mail.<kind>.note` | the note under the line ("If you did not ask for this…") |
| `mail.<kind>.validity` | how long the link works: "one hour" (reset), "7 days" (invite) |
| `mail.fallback` | the text above the copyable link |
| `mail.footer` | the footer |

A text may use only the `{…}` placeholders that the English source of the same key uses: the
i18n loader refuses an override that names another one ([i18n.md](i18n.md#validation-and-failure)).

| Key | Placeholders |
|---|---|
| `mail.<kind>.body` | `{link}` (required, once, on its own line), `{validity}` |
| `mail.<kind>.intro` | `{recipient}` (the account e-mail), `{validity}` |
| every other `mail.*` key | none |

In the HTML, the layout placeholders `${recipient}` and `${validity}` (below) put these values
anywhere in the body.

Limits: a text has at most 2000 characters. A longer text, or a `body` that does not hold
`{link}` once on its own line, is replaced by the English text that Agento ships.

## 3. Layout and logo

Declare the layout (and an optional logo) in the module's `di.json`:

```json
{"mail_templates": {"account": {"html": "mail/account.html", "logo": "mail/logo.png"}}}
```

Start from a copy of the built-in layout:

- in an installed project: `.venv/lib/python3.12/site-packages/agento/framework/access/templates/account_mail.html`;
- in the repository: `src/agento/framework/access/templates/account_mail.html`.

One layout serves both kinds; the words make the difference.

### Placeholders

Write a placeholder as `${name}`. Write `$$` for a dollar sign; any other `$` is refused.

| Placeholder | Value |
|---|---|
| `${link}` | the token link |
| `${subject}` | `mail.<kind>.subject` |
| `${preheader}` | `mail.<kind>.preheader` |
| `${heading}` | `mail.<kind>.heading` |
| `${intro}` | `mail.<kind>.intro` |
| `${button}` | `mail.<kind>.button` |
| `${fallback}` | `mail.fallback` |
| `${note}` | `mail.<kind>.note` |
| `${footer}` | `mail.footer` |
| `${recipient}` | the account e-mail |
| `${validity}` | `mail.<kind>.validity` |
| `${lang}` | the language tag, for `<html lang="${lang}">` |

Every value is HTML-escaped. A text from a catalog cannot add markup.

### Rules

The layout is checked when `module:validate` runs and again when `web` loads it. A layout that
breaks a rule is not used: the mail gets the built-in layout and `web` logs
`account mail layout skipped: module=<name> reason=the layout is refused: run module:validate`.
The log line quotes nothing from the layout; `module:validate` shows the reason. When the rendered
HTML part is larger than 512 KiB, the built-in layout is used, and when that is too large as well, the
mail is sent as plain text only (`reason=the rendered mail is larger than 512 KiB`).

- `${link}` must be the **whole** `href` of at least one `<a>` inside `<body>`. It may also be
  visible text in `<body>`, but inside an `<a>` only when that `<a>` has `href="${link}"`, so the
  visible address is always the address that opens. It may not be anywhere else: not in another
  attribute, not in part of a URL, not in a comment, not in `<head>`, `<style>` or `<title>`.
- No `<a>` inside an `<a>`. Inside `<style>` and `<title>` only text, closed by its own end tag.
  An end tag that closes open elements (`</div>` over an open `<p>`) is written out in full in
  the sent mail.
- `${lang}` may only be the whole value of a `lang` attribute. Every other placeholder may only
  be text in `<body>`.
- Elements: `html head meta title style body table thead tbody tfoot tr td th div span p a img br
  hr h1`–`h6` `strong b em i u small center font ul ol li blockquote sup sub`. No `script`,
  `link`, `base`, `iframe`, `form`, `svg`, no `<meta http-equiv>`.
- Only `meta`, `br`, `hr` and `img` may close themselves (`<br/>`).
- Attributes: `style class id align valign width height border cellpadding cellspacing role bgcolor
  color lang dir alt title name content charset face size colspan rowspan target rel aria-*`;
  `href` only on `<a>` (`${link}`, `https://…` or `mailto:…`); `src` only on `<img>`
  (`cid:logo` or `https://…`). No `on…` attribute, no attribute twice.
- CSS (`<style>` and `style="…"`) has no `url(`, `image-set(`, `@import`, `@font-face`, `\` or `<`.
- A declared logo needs `<img src="cid:logo" …>`, and `cid:logo` needs a declared logo.
- Comments are removed from the sent mail (also Outlook conditional comments).
- Sizes: the layout file is at most 64 KiB and has at most 64 placeholders; the logo is a `.png`,
  `.jpg`, `.jpeg` or `.gif` of at most 256 KiB; the rendered HTML part is at most 512 KiB (before
  MIME encoding; the text part and the logo come on top of it).
- Both paths are relative and stay inside the module (no `..`, no symlink out).

Why the logo is an attached `cid:` image: several mail clients block remote images by default, and
Gmail and Outlook drop `data:` images.

## 4. Which module wins

The last enabled module in dependency order that declares `mail_templates` gives the layout
(`sequence` first; modules with no dependency between them sort by `order`, then by name). The
declaration is read from `di.json`, or from the `provides` key of `module.json` when `di.json` is
absent, unreadable or empty (`{}`), the same way `module:validate` reads it. For the words, the usual i18n layer order applies
([i18n.md](i18n.md#layers)). The module lives in `app/code/`, so an `agento-core` upgrade does
not touch it.

`web` reads the layout once, when it sends the first account mail: restart `web` after a change.

## 5. Preview and test

```bash
bin/agento module:validate acme_mail                          # the layout and logo pass the rules
bin/agento mail:preview invite --locale pl > invite.html       # open in a browser
bin/agento mail:preview reset --format text                    # the plain-text part
bin/agento mail:preview invite --format eml > invite.eml       # open in Apple Mail, Outlook, …
```

`mail:preview` ([docs/cli/mail.md](../cli/mail.md)) uses the same layout and words as a real mail,
with the fake link `https://panel.example.com/<kind>#PREVIEW-NOT-A-TOKEN` and the recipient
`you@example.com`. It opens no database and sends nothing.

To test a real mail, invite a test address from the panel (**Users → Invite**).

## 6. Events

A module can react when an account mail goes out or fails, and to the account actions: see the
`mail_*` and `account_*` rows in [events.md](../architecture/events.md#mail-and-accounts). No
payload carries an address, a token, a link or a text of the mail. There is no event that can
change a mail before it is sent: branding is the layout and the words above.
