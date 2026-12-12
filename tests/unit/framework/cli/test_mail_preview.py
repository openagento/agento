"""mail:preview — renders a project's branded account mail from files only: no DB, no bootstrap, no token."""
from __future__ import annotations

import email
import email.policy
import sys

import pytest

from agento.framework import bootstrap, cli, i18n, mail
from agento.framework.access import account_mail
from agento.framework.cli import mail as preview
from agento.framework.commands import resolve_shortcut
from tests.module_writer import write_module

PNG = b"\x89PNG\r\n\x1a\n" + b"\1" * 16
LAYOUT = ('<html lang="${lang}"><body><img src="cid:logo" alt="ACME"><h1>${heading}</h1>'
          '<a href="${link}">${button}</a><p>ACME-FOOTER</p></body></html>')


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A user-modules dir with one branded module: layout, logo and a Polish override."""
    module = write_module(
        tmp_path / "code", "acme_mail",
        di_json={"mail_templates": {"account": {"html": "mail/account.html", "logo": "mail/logo.png"}}},
        i18n_json={"version": 1, "overrides": {"pl": "i18n/override/pl.json"}},
        **{"mail/account.html": LAYOUT, "i18n/override/pl.json": {"panel": {"mail.invite.heading": "Witaj w ACME"}}},
    )
    (module / "mail" / "logo.png").write_bytes(PNG)
    monkeypatch.setattr(bootstrap, "USER_MODULES_DIR", str(tmp_path / "code"))

    def no_db(*_a, **_k):
        raise AssertionError("mail:preview opened a database connection")

    def no_bootstrap(*_a, **_k):
        raise AssertionError("mail:preview ran bootstrap()")

    monkeypatch.setattr("pymysql.connect", no_db)
    monkeypatch.setattr(bootstrap, "bootstrap", no_bootstrap)
    mail._enabled_modules.cache_clear()
    account_mail.layout.cache_clear()
    i18n.install(None)
    yield
    mail._enabled_modules.cache_clear()
    account_mail.layout.cache_clear()
    i18n.install(None)


def run(monkeypatch, capfdbinary, *args: str) -> bytes:
    monkeypatch.setattr(sys, "argv", ["agento", "--local", *args])
    cli.main()
    return capfdbinary.readouterr().out


@pytest.mark.parametrize("command", ["mail:preview", "ma:pr"])
def test_the_html_preview_shows_the_project_brand_and_a_fake_link(project, monkeypatch, capfdbinary, command):
    page = run(monkeypatch, capfdbinary, command, "invite", "--locale", "pl").decode()
    assert "Witaj w ACME" in page and "ACME-FOOTER" in page and '<html lang="pl">' in page
    assert 'href="https://panel.example.com/invite#PREVIEW-NOT-A-TOKEN"' in page
    assert 'src="data:image/png;base64,' in page and "cid:logo" not in page


def test_the_text_preview(project, monkeypatch, capfdbinary):
    text = run(monkeypatch, capfdbinary, "mail:preview", "reset", "--format", "text").decode()
    assert "https://panel.example.com/reset#PREVIEW-NOT-A-TOKEN" in text and "one hour" in text


def test_the_eml_preview_is_the_message_the_send_path_builds(project, monkeypatch, capfdbinary):
    raw = run(monkeypatch, capfdbinary, "mail:preview", "invite", "--format", "eml", "--base", "https://p.acme.test")
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    composed = account_mail.compose("invite", None, "https://p.acme.test", preview.PREVIEW_TOKEN,
                                    preview.PREVIEW_RECIPIENT)
    assert msg.get_body(("html",)).get_content().rstrip("\n") == composed.html
    assert msg.get_body(("plain",)).get_content().strip() == composed.text.strip()
    logo = [p for p in msg.walk() if p["Content-ID"] == "<logo>"]
    assert len(logo) == 1 and logo[0].get_content() == PNG


def test_the_shortcut_resolves():
    cli._register_framework_commands()
    assert resolve_shortcut("ma:pr") == "mail:preview"


def test_an_html_preview_that_would_inline_the_logo_past_the_bound_is_refused(project, tmp_path, monkeypatch,
                                                                             capfdbinary):
    imgs = '<img src="cid:logo" alt="">' * 2000
    module = write_module(
        tmp_path / "big", "big_mail",
        di_json={"mail_templates": {"account": {"html": "mail/account.html", "logo": "mail/logo.png"}}},
        **{"mail/account.html": f'<html><body>{imgs}<a href="${{link}}">x</a></body></html>'},
    )
    (module / "mail" / "logo.png").write_bytes(PNG + b"\0" * 200_000)
    monkeypatch.setattr(bootstrap, "USER_MODULES_DIR", str(tmp_path / "big"))
    mail._enabled_modules.cache_clear()
    account_mail.layout.cache_clear()
    with pytest.raises(SystemExit) as stopped:
        run(monkeypatch, capfdbinary, "mail:preview", "invite")
    assert "use --format eml" in str(stopped.value.code)
    assert capfdbinary.readouterr().out == b""


def test_the_preview_bound_counts_utf8_bytes_not_characters(project, tmp_path, monkeypatch):
    # A large logo: the inlined page is larger than the composed mail, so only the preview bound is hit.
    (tmp_path / "code" / "acme_mail" / "mail" / "logo.png").write_bytes(PNG + b"\0" * 20_000)
    account_mail.layout.cache_clear()
    english = account_mail._english()
    monkeypatch.setattr(account_mail, "_text",
                        lambda tag, key: "ż" * 500 if key.endswith("heading") else english[key])
    page = preview.render("invite", None, "html")  # holds the inlined logo
    assert len(page.decode()) < len(page)
    monkeypatch.setattr(account_mail, "MAX_RENDERED_BYTES", len(page.decode()))  # fits in characters only
    with pytest.raises(ValueError, match="use --format eml"):
        preview.render("invite", None, "html")
    monkeypatch.setattr(account_mail, "MAX_RENDERED_BYTES", len(page))
    assert preview.render("invite", None, "html") == page
