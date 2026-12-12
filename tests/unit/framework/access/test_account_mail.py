"""framework/access/account_mail: the layout check, the canonical copy, the composer (D-MAIL-1)."""
from __future__ import annotations

import copy
import dataclasses
import logging
import os

import pytest

from agento.framework import i18n, mail
from agento.framework.access import account_flows, account_mail
from agento.framework.module_loader import parse_module_dir
from tests.module_writer import write_module

BASE = "https://panel.example.com"
TOKEN = "tok3n-AbC_123"
LINK_INVITE = f"{BASE}/invite#{TOKEN}"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
GOOD = '<html lang="${lang}"><head><title>x</title></head><body><p>${heading}</p><a href="${link}">${button}</a></body></html>'


@pytest.fixture(autouse=True)
def built_in(monkeypatch):
    i18n.install(i18n.load(i18n.ordered_sources([])))
    monkeypatch.setattr(mail, "_enabled_modules", lambda: [])
    account_mail.layout.cache_clear()
    yield
    account_mail.layout.cache_clear()
    i18n.install(None)


def texts(tag: str = "en", **messages: str) -> None:
    catalogs = i18n.load(i18n.ordered_sources([]))
    found = copy.deepcopy(catalogs.messages)
    found[tag]["panel"].update(messages)
    i18n.install(dataclasses.replace(catalogs, messages=found))


def brand(monkeypatch, tmp_path, layout: str, *, logo: bytes | None = None, name: str = "brand", **more):
    files = {"mail/account.html": layout}
    decl = {"html": "mail/account.html"}
    if logo is not None:
        decl["logo"] = "mail/logo.png"
    module = write_module(tmp_path, name, di_json={"mail_templates": {"account": decl}}, **files, **more)
    if logo is not None:
        (module / "mail" / "logo.png").write_bytes(logo)
    manifest = parse_module_dir(module)
    monkeypatch.setattr(mail, "_enabled_modules", lambda: [manifest])
    account_mail.layout.cache_clear()
    return module


def invite(**kw):
    return account_mail.compose("invite", kw.get("locale"), BASE, TOKEN, kw.get("recipient", "ala@example.com"))


def outside_link(page: str, link: str) -> str:
    return page.replace(f'href="{link}"', "").replace(f">{link}<", "")


# --- the built-in mail ----------------------------------------------------------------------------

def test_the_built_in_mail_has_text_and_html_and_the_link_only_in_the_anchor_and_its_text():
    composed = invite()
    assert composed.subject == "You are invited to Agento"
    assert LINK_INVITE in composed.text and "7 days" in composed.text
    assert f'href="{LINK_INVITE}"' in composed.html and f">{LINK_INVITE}<" in composed.html
    assert TOKEN not in outside_link(composed.html, LINK_INVITE)
    assert "ala@example.com" in composed.html and "for 7 days" in composed.html
    assert '<html lang="en">' in composed.html and composed.logo is None


def test_the_language_of_the_recipient_is_used_and_an_unknown_one_is_english():
    assert invite(locale="pl").subject == "Zaproszenie do Agento"
    assert '<html lang="pl">' in invite(locale="pl").html
    assert invite(locale="xx").subject == "You are invited to Agento"


def test_the_validity_text_matches_the_token_lifetimes():
    assert account_flows.RESET_TTL_SECONDS == 3600
    assert account_flows.INVITE_TTL_SECONDS == 7 * 24 * 3600
    assert account_mail._english()["mail.reset.validity"] == "one hour"
    assert account_mail._english()["mail.invite.validity"] == "7 days"


def test_every_built_in_mail_text_is_in_bounds_and_each_body_has_its_link_line():
    for tag in ("en", "pl"):
        panel = i18n.current().messages[tag]["panel"]
        for key, value in panel.items():
            if key.startswith("mail."):
                assert len(value) <= account_mail.MAX_TEXT_CHARS, key
        for kind in account_mail.KINDS:
            assert account_mail._plain_ok(panel[f"mail.{kind}.body"]), (tag, kind)


def test_the_canonical_copy_is_stable_when_checked_again():
    layout = account_mail.builtin()
    assert account_mail._canonical(layout.html, False) == layout.html


def test_the_built_in_layout_with_the_largest_texts_is_far_under_the_size_limit():
    values = dict.fromkeys(account_mail.PLACEHOLDERS, "&#x27;" * account_mail.MAX_TEXT_CHARS)
    assert account_mail._size(account_mail.builtin().html, values) < account_mail.MAX_RENDERED_BYTES


# --- words: escaping, holes, bounds ---------------------------------------------------------------

def test_a_text_is_escaped_and_link_in_an_html_text_stays_literal():
    texts(**{"mail.invite.heading": "<script>x()</script>", "mail.invite.intro": "go to {link} now"})
    composed = invite()
    assert "<script>" not in composed.html and "&lt;script&gt;" in composed.html
    assert "go to {link} now" in composed.html
    assert TOKEN not in outside_link(composed.html, LINK_INVITE)


@pytest.mark.parametrize("body", [
    "click https://other.example/?u={link}",
    "{link}\n{link}",
    "no link at all",
])
def test_a_plain_text_override_that_does_not_hold_the_link_on_its_own_line_is_replaced_by_english(body):
    texts(**{"mail.invite.body": body})
    composed = invite()
    assert composed.text.startswith("An administrator invited you to Agento.")
    assert composed.text.count(LINK_INVITE) == 1 and "other.example" not in composed.text


def test_an_override_over_the_size_bound_is_replaced_by_english():
    texts(**{"mail.invite.heading": "x" * (account_mail.MAX_TEXT_CHARS + 1)})
    assert "You are invited to Agento" in invite().html


def test_a_value_cannot_add_a_hole():
    composed = invite(recipient="a{link}@example.com")
    assert "a{link}@example.com" in composed.html


# --- layout check ---------------------------------------------------------------------------------

def page(body: str = "", head: str = "") -> str:
    return f'<html><head><title>t</title>{head}</head><body><a href="${{link}}">x</a>{body}</body></html>'


@pytest.mark.parametrize(("layout", "reason"), [
    ("<html><body><a href='$link'>x</a></body></html>", "a $ must be"),
    (page('<a href="${link}" onclick="x">y</a>'), "attribute onclick"),
    (page('<a href="${link}" href="https://x">y</a>'), "duplicate attribute"),
    (page('<p title="${subject}">y</p>'), "${subject} is in a place"),
    (page(head="<style>a{background:url(https://x)}</style>"), "CSS"),
    (page(head='<style>@import "https://x";</style>'), "CSS"),
    (page('<p style="color:\\72 ed">y</p>'), "CSS"),
    (page('<p style="background:&#117;rl(https://x)">y</p>'), "CSS"),
    (page('<p title="&#36;{link}">y</p><!-- ${link} -->'), "${link} is in a place"),
    ('<html><head><style/></head><body><a href="${link}">x</a></body></html>', "<style/>"),
    ('<html><head><a href="${link}">x</a></head><body></body></html>', "inside <body>"),
    (page('<link rel="stylesheet" href="https://x">'), "element <link>"),
    (page("<svg></svg>"), "element <svg>"),
    (page('<img src="http://x/a.png">'), "src must"),
    (page('<img src="${link}">'), "src must"),
    (page('<a href="https://x/?u=${link}">y</a>'), "${link} is in a place"),
    (page(head="<style>p{} ${link}</style>"), "${link} is in a place"),
    (page('<p href="${link}">y</p>'), "attribute href on <p>"),
    (page(head='<base href="https://x">'), "element <base>"),
    (page("${x}"), "unknown placeholder"),
    (page('<img src="cid:logo">'), "no logo is declared"),
    (page(head='<meta http-equiv="refresh" content="0">'), "http-equiv"),
    ("<html><body><p>${heading}</p></body></html>", "has no ${link}"),
    (page("".join("${note}" for _ in range(account_mail.MAX_PLACEHOLDERS))), "more than"),
    (page('<a href="https://evil.example">${link}</a>'), "inside its own <a"),
    (page('<a href="https://x"><b>${link}</b></a>'), "inside its own <a"),
    (page('<a href="${link}"><a href="https://x">y</a></a>'), "<a> inside an <a>"),
    ('<html><head><title>t</head><body><a href="${link}">x</a></body></html>', "<style> or <title>"),
    ('<html><body><div><title>t</div><a href="${link}">x</a></body></html>', "<style> or <title>"),
])
def test_a_layout_is_refused(layout, reason):
    found = account_mail.check_layout(layout, has_logo=False)
    assert found is not None and reason in found


def test_a_good_layout_passes_and_literal_dollars_survive():
    assert account_mail.check_layout(GOOD, has_logo=False) is None
    assert "$$5" in account_mail._canonical(page("<p>$$5</p>"), False)


def test_a_dollar_from_a_character_reference_cannot_form_a_placeholder(monkeypatch, tmp_path):
    brand(monkeypatch, tmp_path, page("<p>&#36;{link}</p>"))
    composed = invite()
    assert "${link}" in composed.html
    assert TOKEN not in outside_link(composed.html, LINK_INVITE)


def test_the_mail_carries_the_canonical_copy_without_comments(monkeypatch, tmp_path):
    brand(monkeypatch, tmp_path, page("<!--><link rel=stylesheet href=https://x>--><p>ok</p>"))
    composed = invite()
    assert "<link" not in composed.html and "<!--" not in composed.html
    assert composed.html.startswith("<!DOCTYPE html>")


# --- modules: precedence, files, refusals ---------------------------------------------------------

def test_a_module_layout_and_logo_are_used(monkeypatch, tmp_path):
    brand(monkeypatch, tmp_path, GOOD.replace("</body>", '<img src="cid:logo" alt="ACME"></body>'), logo=PNG)
    composed = invite()
    assert '<img src="cid:logo" alt="ACME">' in composed.html
    assert composed.logo == (PNG, "png")
    msg = mail.build_message("f@example.com", "", "t@example.com", composed.subject, composed.text,
                             html=composed.html, related=composed.logo)
    images = [part for part in msg.walk() if part.get_content_maintype() == "image"]
    assert len(images) == 1 and images[0]["Content-ID"] == "<logo>" and images[0].get_content() == PNG
    assert msg.get_content_type() == "multipart/alternative"


def test_the_last_module_in_dependency_order_wins(monkeypatch, tmp_path):
    def module(name, text, **manifest):
        root = write_module(tmp_path, name, di_json={"mail_templates": {"account": {"html": "m.html"}}},
                            m_html=text, module_json=manifest)
        return parse_module_dir(root)

    a = module("zeta", GOOD.replace("${heading}", "FROM-ZETA"))
    b = module("alpha", GOOD.replace("${heading}", "FROM-ALPHA"), sequence=["zeta"])
    monkeypatch.setattr(mail, "_enabled_modules", lambda: [b, a])
    assert "FROM-ALPHA" in invite().html


def test_a_refused_layout_gives_the_built_in_and_one_log_line_with_no_content(monkeypatch, tmp_path, caplog):
    brand(monkeypatch, tmp_path, page('<p title="${subject}">SECRET-LAYOUT-TEXT</p>'))
    with caplog.at_level(logging.WARNING, logger=account_mail.__name__):
        composed = invite()
    assert "Agento" in composed.html and "SECRET-LAYOUT-TEXT" not in composed.html
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [f"account mail layout skipped: module=brand reason={account_mail._REFUSED}"]


def test_the_runtime_log_quotes_no_name_from_the_layout(monkeypatch, tmp_path, caplog):
    brand(monkeypatch, tmp_path, page('<marquee data-evil="1">y</marquee>${evilname}'))
    with caplog.at_level(logging.WARNING, logger=account_mail.__name__):
        invite()
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "marquee" not in logged and "evil" not in logged and account_mail._REFUSED in logged


def test_when_no_layout_fits_the_bound_the_mail_is_text_only_with_its_link(monkeypatch, tmp_path, caplog):
    base = "https://panel.example.com/" + "a" * account_mail.MAX_RENDERED_BYTES
    with caplog.at_level(logging.WARNING, logger=account_mail.__name__):
        composed = account_mail.compose("invite", None, base, TOKEN, "ala@example.com")
    assert composed.html is None and composed.logo is None and f"{base}/invite#{TOKEN}" in composed.text
    assert [r.getMessage() for r in caplog.records] == [
        f"account mail layout skipped: module=built-in reason={account_mail._TOO_LARGE}"]


def test_a_too_large_module_layout_falls_back_to_the_built_in_once(monkeypatch, tmp_path, caplog):
    brand(monkeypatch, tmp_path, GOOD.replace("${heading}", "${heading}" * 60))
    texts(**{"mail.invite.heading": "\"" * account_mail.MAX_TEXT_CHARS})
    with caplog.at_level(logging.WARNING, logger=account_mail.__name__):
        composed = invite()
    assert composed.html is not None and len(composed.html.encode()) <= account_mail.MAX_RENDERED_BYTES
    assert [r.getMessage() for r in caplog.records] == [
        f"account mail layout skipped: module=brand reason={account_mail._TOO_LARGE}"]


def test_an_end_tag_that_closes_open_elements_closes_them_in_the_canonical_copy():
    out = account_mail._canonical('<html><body><div><p><a href="${link}">x</a></div><p>${note}</p></body></html>',
                                  has_logo=False)
    assert '<a href="${link}">x</a></p></div><p>${note}</p>' in out


@pytest.mark.parametrize("problem", ["missing", "symlink", "big_layout", "big_logo", "suffix", "dotdot",
                                     "nul", "directory", "unreadable", "absolute"])
def test_a_bad_file_is_refused(tmp_path, problem):
    module = write_module(tmp_path, "brand", **{"mail/account.html": GOOD})
    decl = {"html": "mail/account.html"}
    if problem == "missing":
        decl["html"] = "mail/none.html"
    elif problem == "symlink":
        (tmp_path / "outside.html").write_text(GOOD)
        os.symlink(tmp_path / "outside.html", module / "mail" / "out.html")
        decl["html"] = "mail/out.html"
    elif problem == "big_layout":
        (module / "mail" / "account.html").write_text(GOOD + " " * account_mail.MAX_LAYOUT_BYTES)
    elif problem == "big_logo":
        (module / "mail" / "logo.png").write_bytes(b"x" * (account_mail.MAX_LOGO_BYTES + 1))
        decl["logo"] = "mail/logo.png"
    elif problem == "suffix":
        decl["html"] = "module.json"
    elif problem == "nul":
        decl["html"] = "mail/acc\0ount.html"
    elif problem == "directory":
        (module / "mail" / "dir.html").mkdir()
        decl["html"] = "mail/dir.html"
    elif problem == "unreadable":
        (module / "mail" / "account.html").chmod(0)
    elif problem == "absolute":
        decl["html"] = str(module / "mail" / "account.html")
    else:
        decl["html"] = "../brand/mail/account.html"
    found = account_mail.load_declared(module, decl)
    assert isinstance(found, str) and found.startswith(("html:", "logo:"))
    assert str(decl["html"]) not in found  # a reason names the key, never the declared value


@pytest.mark.parametrize("decl", [{"account": {"html": "mail/account.html"}, "welcome": {}}, {"account": "x"}, []])
def test_one_reader_refuses_a_bad_declaration_for_validation_and_runtime(monkeypatch, tmp_path, decl):
    from agento.framework.module_validator import validate_module

    module = write_module(tmp_path, "brand", di_json={"mail_templates": decl}, **{"mail/account.html": GOOD})
    assert any(e.startswith("mail_templates:") for e in validate_module(module))
    manifest = parse_module_dir(module)
    monkeypatch.setattr(mail, "_enabled_modules", lambda: [manifest])
    account_mail.layout.cache_clear()
    assert account_mail.layout() is account_mail.builtin()


def test_an_inline_module_json_declaration_is_validated_and_used(monkeypatch, tmp_path):
    from agento.framework.module_validator import validate_module

    provides = {"mail_templates": {"account": {"html": "mail/account.html"}}}
    module = write_module(tmp_path, "brand", module_json={"provides": provides},
                          **{"mail/account.html": GOOD.replace("${heading}", "INLINE")})
    assert validate_module(module) == []
    (module / "mail" / "account.html").write_text("<p>${link}</p>")
    assert any(e.startswith("mail_templates:") for e in validate_module(module))
    (module / "mail" / "account.html").write_text(GOOD.replace("${heading}", "INLINE"))
    manifest = parse_module_dir(module)
    monkeypatch.setattr(mail, "_enabled_modules", lambda: [manifest])
    account_mail.layout.cache_clear()
    assert "INLINE" in invite().html


def test_a_subject_with_a_line_break_is_replaced_by_english():
    texts(**{"mail.invite.subject": "Hello\nBcc: x@example.com"})
    assert invite().subject == account_mail._english()["mail.invite.subject"]


def test_a_layout_is_read_once_per_process(monkeypatch, tmp_path):
    module = brand(monkeypatch, tmp_path, GOOD.replace("${heading}", "FIRST"))
    assert "FIRST" in invite().html
    (module / "mail" / "account.html").write_text(page('<p title="${subject}">x</p>'))
    assert "FIRST" in invite().html  # cached
    account_mail.layout.cache_clear()  # a new process checks the file again
    assert "FIRST" not in invite().html and "You are invited to Agento" in invite().html


def test_the_rendered_size_is_exact_and_bounded(monkeypatch, tmp_path):
    brand(monkeypatch, tmp_path, GOOD.replace("${heading}", "$$" * 6000 + "${heading}"))  # larger than the built-in
    size = len(invite().html.encode())
    monkeypatch.setattr(account_mail, "MAX_RENDERED_BYTES", size)
    assert "$" * 6000 in invite().html  # exactly at the limit: the module layout
    monkeypatch.setattr(account_mail, "MAX_RENDERED_BYTES", size - 1)
    fallback = invite().html
    assert fallback is not None and "$" * 6000 not in fallback  # one byte over: the built-in


@pytest.mark.parametrize("error", [AssertionError("unknown status keyword"), ValueError("odd")])
def test_a_parser_failure_is_refused_in_validation_and_at_send(monkeypatch, tmp_path, caplog, error):
    """html.parser raises on some markup in some Python versions (3.12: AssertionError on <![x]>,
    3.13 reads it as a comment), so the failure is injected: the boundary is what is tested."""
    from agento.framework.module_validator import validate_module

    def broken(self, data):
        raise error

    module = brand(monkeypatch, tmp_path, GOOD)
    monkeypatch.setattr(account_mail._Checker, "feed", broken)
    assert account_mail.check_layout(GOOD, has_logo=False) == "the layout is not well-formed HTML"
    assert any("not well-formed" in e for e in validate_module(module))
    monkeypatch.setattr(account_mail, "builtin", lambda: account_mail.Layout(html="<p>BUILT-IN ${link}</p>",
                                                                             logo=None, module=None))
    with caplog.at_level(logging.WARNING, logger=account_mail.__name__):
        composed = invite()
    assert composed.html == f"<p>BUILT-IN {LINK_INVITE}</p>"
    assert [r.getMessage() for r in caplog.records] == [
        f"account mail layout skipped: module=brand reason={account_mail._REFUSED}"]
