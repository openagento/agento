"""CLI command: ``mail:preview`` — render an account mail with a fake link.

It reads only files (the enabled modules, their i18n catalogs and the mail layout): no database,
no token, no mail sent. It skips ``bootstrap()`` (``_NO_BOOTSTRAP_COMMANDS``), so no module config
is resolved and no observer runs.
"""
from __future__ import annotations

import argparse
import base64
import sys

PREVIEW_TOKEN = "PREVIEW-NOT-A-TOKEN"
PREVIEW_BASE = "https://panel.example.com"
PREVIEW_RECIPIENT = "you@example.com"
PREVIEW_FROM = "Agento <no-reply@example.com>"


def render(kind: str, locale: str | None, fmt: str, base: str = PREVIEW_BASE) -> bytes:
    from .. import mail
    from ..access import account_mail

    composed = account_mail.compose(kind, locale, base.rstrip("/"), PREVIEW_TOKEN, PREVIEW_RECIPIENT)
    if fmt == "text":
        return (composed.text.rstrip("\n") + "\n").encode()
    if fmt == "eml":
        msg = mail.build_message(PREVIEW_FROM, "", PREVIEW_RECIPIENT, composed.subject, composed.text,
                                 html=composed.html, related=composed.logo)
        return msg.as_bytes()
    page = composed.html
    if page is None:
        raise ValueError("no layout fits the size bound: the mail is text only, use --format text")
    if composed.logo is not None:  # a browser cannot read cid:, so the preview inlines the logo
        data, subtype = composed.logo
        uri = f"data:image/{subtype};base64,{base64.b64encode(data).decode()}"
        uses = page.count('src="cid:logo"')
        size = len(page.encode()) + uses * (len(uri) - len("cid:logo"))  # the exact UTF-8 size (CODE-8)
        if size > account_mail.MAX_RENDERED_BYTES:
            raise ValueError("the preview with the logo inlined is larger than "
                             f"{account_mail.MAX_RENDERED_BYTES // 1024} KiB: use --format eml")
        page = page.replace('src="cid:logo"', f'src="{uri}"')
    return page.encode()


class MailPreviewCommand:
    @property
    def name(self) -> str:
        return "mail:preview"

    @property
    def shortcut(self) -> str:
        return "ma:pr"

    @property
    def help(self) -> str:
        return "Print an account mail (invite or reset) with a fake link: html, text or eml"

    def configure(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("kind", choices=["invite", "reset"])
        parser.add_argument("--locale", default=None, help="language tag, e.g. pl (default: en)")
        parser.add_argument("--format", dest="fmt", choices=["html", "text", "eml"], default="html")
        parser.add_argument("--base", default=PREVIEW_BASE, help="the panel address in the fake link (https://…)")

    def execute(self, args: argparse.Namespace) -> None:
        if not args.base.startswith("https://"):
            sys.exit("--base must start with https://")
        try:
            page = render(args.kind, args.locale, args.fmt, args.base)
        except ValueError as error:
            sys.exit(str(error))
        sys.stdout.flush()
        sys.stdout.buffer.write(page)
        sys.stdout.buffer.flush()
