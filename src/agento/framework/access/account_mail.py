"""Account mail (invitation, password reset): the one composer (D-MAIL-1).

A mail has a plain-text part and an HTML part, with an optional inline logo. The words come from
the ``panel`` i18n catalog (``mail.*`` keys, a module changes them with an ``overrides`` file). The
HTML part comes from a **layout**: the built-in ``templates/account_mail.html``, or the file the
last enabled module declares in ``di.json`` ``mail_templates.account``.

A layout is data, never code. It is checked once, on the parsed HTML, and the mail carries a
canonical copy of what was checked, so a layout can place the token link only as the whole
``href`` of an ``<a>`` or as visible text, and it cannot fetch anything (SEC-4, SEC-5).
"""
from __future__ import annotations

import functools
import html
import json
import logging
import re
import secrets
import string
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from .. import i18n, mail

logger = logging.getLogger(__name__)

PLACEHOLDERS = frozenset({"link", "subject", "preheader", "heading", "intro", "button", "fallback", "note",
                          "footer", "recipient", "validity", "lang"})
MAX_LAYOUT_BYTES = 64 * 1024
MAX_LOGO_BYTES = 256 * 1024
MAX_TEXT_CHARS = 2000
MAX_PLACEHOLDERS = 64
MAX_RENDERED_BYTES = 512 * 1024
LOGO_TYPES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif"}
KINDS = ("invite", "reset")

_BUILTIN_DIR = Path(__file__).parent
_BUILTIN = {"html": "templates/account_mail.html"}
_TEXT_KEYS = ("subject", "preheader", "heading", "intro", "button", "note")
_SHARED_KEYS = ("fallback", "footer")

_TAGS = frozenset(["html", "head", "meta", "title", "style", "body", "table", "thead", "tbody", "tfoot", "tr", "td", "th", "div", "span", "p", "a", "img", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "em", "i", "u", "small", "center", "font", "ul", "ol", "li", "blockquote", "sup", "sub"])
_VOID = frozenset({"meta", "br", "hr", "img"})
_RAW = frozenset({"style", "title"})
_NO_PLACEHOLDER = frozenset({"head", "style", "title"})
_ATTRS = frozenset(["style", "class", "id", "align", "valign", "width", "height", "border", "cellpadding", "cellspacing", "role", "bgcolor", "color", "lang", "dir", "alt", "title", "name", "content", "charset", "face", "size", "colspan", "rowspan", "target", "rel"])
_CSS_FETCH = ("url(", "image-set(", "@import", "@font-face", "\\", "<")


class _Template(string.Template):
    """``$$`` is a literal ``$`` and ``${name}`` a placeholder; any other ``$`` is invalid (D2)."""

    flags = re.RegexFlag(0)
    pattern = r"""
    \$(?:
      (?P<escaped>\$) |
      \{(?P<braced>[a-z_][a-z0-9_]*)\} |
      (?P<named>(?!)) |
      (?P<invalid>)
    )
    """  # pyright: ignore[reportAssignmentType]  (string.Template compiles it)


@dataclass(frozen=True)
class Layout:
    html: str                          # the canonical text, ``${name}`` placeholders, ``$$`` for ``$``
    logo: tuple[bytes, str] | None     # (image bytes, image subtype)
    module: str | None                 # None: the built-in layout


@dataclass(frozen=True)
class Composed:
    subject: str
    text: str
    html: str | None  # None: no layout fits the size bound, the mail is text only
    logo: tuple[bytes, str] | None


class _Refused(Exception):
    pass


class _Checker(HTMLParser):
    """Parses the layout rendered with sentinels, refuses what is not allowed, keeps the token stream."""

    def __init__(self, sentinels: dict[str, str], has_logo: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.sentinels = sentinels
        self.has_logo = has_logo
        self.stack: list[str] = []
        self.out: list[str] = []
        self.allowed = dict.fromkeys(sentinels, 0)
        self.anchors = 0
        self.logo_used = False
        self.css = ""
        self.in_link = False  # the open <a> has href="${link}"

    def _found(self, text: str) -> list[str]:
        return [name for name, sentinel in self.sentinels.items() if sentinel in text]

    def _css(self, text: str) -> None:
        lowered = text.lower()
        if any(bad in lowered for bad in _CSS_FETCH):
            raise _Refused("CSS may not fetch anything or use an escape (url(, image-set(, @import, @font-face, \\, <)")

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], closed: bool) -> None:
        if tag not in _TAGS:
            raise _Refused(f"element <{tag}> is not allowed")
        if closed and tag not in _VOID:
            raise _Refused(f"<{tag}/> is not allowed: only meta, br, hr and img may close themselves")
        if any(t in _RAW for t in self.stack):
            raise _Refused(f"element <{tag}> inside <style> or <title>")
        if tag == "a":
            if "a" in self.stack:
                raise _Refused("an <a> inside an <a> is not allowed")
            self.in_link = False
        names = [name for name, _ in attrs]
        if len(names) != len(set(names)):
            raise _Refused(f"<{tag}> has a duplicate attribute")
        kept = []
        for name, value in attrs:
            value = value or ""
            if name == "href" and tag == "a":
                self._href(value)
            elif name == "src" and tag == "img":
                self._src(value)
            elif name == "lang" and value == self.sentinels["lang"]:
                self.allowed["lang"] += 1
            elif name not in _ATTRS and not name.startswith("aria-"):
                raise _Refused(f"attribute {name} on <{tag}> is not allowed")
            if tag == "meta" and name == "http-equiv":
                raise _Refused("<meta http-equiv> is not allowed")
            if name == "style":
                self._css(value)
            kept.append(f' {name}="{html.escape(value, quote=True)}"')
        self.out.append(f"<{tag}{''.join(kept)}>")
        if tag not in _VOID:
            self.stack.append(tag)

    def _href(self, value: str) -> None:
        if value == self.sentinels["link"]:
            if "body" not in self.stack or any(t in _NO_PLACEHOLDER for t in self.stack):
                raise _Refused("the ${link} anchor must be inside <body>")
            self.allowed["link"] += 1
            self.anchors += 1
            self.in_link = True
        elif not value.lower().startswith(("https://", "mailto:")):
            raise _Refused("href must be ${link}, https://… or mailto:…")

    def _src(self, value: str) -> None:
        if value == "cid:logo":
            if not self.has_logo:
                raise _Refused("cid:logo is used but no logo is declared")
            self.logo_used = True
        elif not value.lower().startswith("https://"):
            raise _Refused("src must be cid:logo or https://…")

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, closed=False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, closed=True)

    def handle_endtag(self, tag):
        if tag not in _TAGS:
            raise _Refused(f"element </{tag}> is not allowed")
        if tag == "style":
            self._css(self.css)  # the whole sheet once more: a chunk boundary cannot split a fetch
            self.css = ""
        if any(t in _RAW for t in self.stack) and self.stack[-1] != tag:
            raise _Refused(f"</{tag}> inside <style> or <title>")
        if tag in self.stack:
            # Close every element this end tag closes, so the canonical copy holds the tree
            # the check saw and a mail client cannot rebuild a different one.
            while (popped := self.stack.pop()) != tag:
                self.out.append(f"</{popped}>")
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if "style" in self.stack:
            self._css(data)
            self.css += data
            self.out.append(data)  # raw text: checked to hold no "<", so no end tag can hide in it
            return
        if "a" in self.stack and not self.in_link and self.sentinels["link"] in data:
            raise _Refused("${link} as the text of a link must be inside its own <a href=\"${link}\">")
        if not any(t in _NO_PLACEHOLDER for t in self.stack):
            for name in self._found(data):
                if name != "lang":
                    self.allowed[name] += data.count(self.sentinels[name])
        self.out.append(html.escape(data, quote=True))

    # Comments, declarations and processing instructions are dropped from the canonical copy.
    def handle_comment(self, data):
        pass

    def handle_decl(self, decl):
        pass

    def handle_pi(self, data):
        pass

    def unknown_decl(self, data):
        pass


def _canonical(text: str, has_logo: bool) -> str:
    template = _Template(text)
    if not template.is_valid():
        raise _Refused("a $ must be $$ or ${name}")
    names = set(template.get_identifiers())
    if unknown := names - PLACEHOLDERS:
        raise _Refused(f"unknown placeholder ${{{sorted(unknown)[0]}}}")
    if "link" not in names:
        raise _Refused("the layout has no ${link}")
    if sum(1 for m in template.pattern.finditer(text) if m.group("braced")) > MAX_PLACEHOLDERS:
        raise _Refused(f"more than {MAX_PLACEHOLDERS} placeholders")
    nonce = secrets.token_hex(8)
    sentinels = {name: f"ph{name}{nonce}" for name in PLACEHOLDERS}
    rendered = template.substitute(sentinels)
    checker = _Checker(sentinels, has_logo)
    try:
        checker.feed(rendered)
        checker.close()
    except _Refused:
        raise
    except Exception:  # html.parser raises on some malformed markup (AssertionError on <![x]>)
        raise _Refused("the layout is not well-formed HTML") from None
    if any(t in _RAW for t in checker.stack):
        raise _Refused("<style> or <title> is not closed")
    if not checker.anchors:
        raise _Refused('the layout needs <a href="${link}"> inside <body>')
    if has_logo and not checker.logo_used:
        raise _Refused('a logo is declared but the layout has no <img src="cid:logo">')
    for name, sentinel in sentinels.items():
        if checker.allowed[name] != rendered.count(sentinel):
            raise _Refused(f"${{{name}}} is in a place it may not be")
    out = "<!DOCTYPE html>\n" + "".join(checker.out).lstrip().replace("$", "$$")
    for name, sentinel in sentinels.items():
        out = out.replace(sentinel, f"${{{name}}}")
    return out


def check_layout(text: str, has_logo: bool) -> str | None:
    """The reason a layout is refused, or None."""
    try:
        _canonical(text, has_logo)
    except _Refused as refused:
        return str(refused)
    return None


def _read(module_dir: Path, key: str, relative: object, suffixes, limit: int) -> bytes:
    """The bytes of a declared file. A reason names the key (``html``, ``logo``), never the
    declared value, so no text of a manifest reaches a log line (SEC-6)."""
    if not isinstance(relative, str) or not relative or "\0" in relative:
        raise _Refused(f"{key}: the path must be a non-empty string")
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise _Refused(f"{key}: the path must be inside the module")
    if path.suffix.lower() not in suffixes:
        raise _Refused(f"{key}: the file must end in {', '.join(sorted(suffixes))}")
    try:
        root = module_dir.resolve(strict=True)
        found = (root / path).resolve(strict=True)
        if not found.is_relative_to(root) or not found.is_file():
            raise _Refused(f"{key}: not a regular file inside the module")
        with found.open("rb") as handle:
            data = handle.read(limit + 1)
    except (OSError, RuntimeError, ValueError):
        raise _Refused(f"{key}: the file cannot be read") from None
    if len(data) > limit:
        raise _Refused(f"{key}: larger than {limit // 1024} KiB")
    return data


def load_declared(module_dir: Path, decl: object, module: str | None = None) -> Layout | str:
    """A ``mail_templates.account`` declaration as a checked ``Layout``, or the reason it is refused.
    The one predicate for ``module:validate`` and the runtime loader (D6)."""
    try:
        if not isinstance(decl, dict) or "html" not in decl or set(decl) - {"html", "logo"}:
            raise _Refused('the declaration must be {"html": "<file>.html", "logo": "<image>" (optional)}')
        raw = _read(module_dir, "html", decl["html"], {".html"}, MAX_LAYOUT_BYTES)
        logo = None
        if "logo" in decl:
            data = _read(module_dir, "logo", decl["logo"], set(LOGO_TYPES), MAX_LOGO_BYTES)
            logo = (data, LOGO_TYPES[Path(decl["logo"]).suffix.lower()])
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _Refused("the layout is not UTF-8") from None
        return Layout(html=_canonical(text, logo is not None), logo=logo, module=module)
    except _Refused as refused:
        return str(refused)


def declaration(provides: object) -> object:
    """The ``mail_templates.account`` value of a module's effective declarations (``di.json`` or
    module.json ``provides``), or a reason string when ``mail_templates`` has another shape.
    The one reader for ``module:validate`` and ``layout()``."""
    decl = provides.get("mail_templates") if isinstance(provides, dict) else None
    if not isinstance(decl, dict) or set(decl) != {"account"}:
        return "'mail_templates' must be an object with the one key 'account'"
    return decl["account"]


def load(module_dir: Path, provides: object, module: str | None = None) -> Layout | str:
    """The checked layout a module declares, or the reason it is refused."""
    decl = declaration(provides)
    return decl if isinstance(decl, str) else load_declared(module_dir, decl, module)


@functools.cache
def builtin() -> Layout:
    found = load_declared(_BUILTIN_DIR, _BUILTIN)
    if isinstance(found, str):
        raise RuntimeError(f"the built-in account mail layout is refused: {found}")
    return found


def _skipped(module: str | None, reason: str) -> None:
    """``reason`` is one of the fixed texts below, never a checker reason: those quote element,
    attribute and placeholder names from the layout, and ``module:validate`` shows them (SEC-6)."""
    logger.warning("account mail layout skipped: module=%s reason=%s", module or "built-in", reason)


_REFUSED = "the layout is refused: run module:validate"
_TOO_LARGE = f"the rendered mail is larger than {MAX_RENDERED_BYTES // 1024} KiB"


@functools.cache
def layout() -> Layout:
    """The layout of the last enabled module (dependency order) that declares one, else the built-in.
    Read once per process, on first use: restart ``web`` after a change (D10)."""
    from ..dependency_resolver import resolve_order

    declaring = [m for m in resolve_order(mail._enabled_modules()) if "mail_templates" in (m.provides or {})]
    if not declaring:
        return builtin()
    last = declaring[-1]
    found = load(Path(last.path), last.provides, last.name)
    if isinstance(found, str):
        _skipped(last.name, _REFUSED)
        return builtin()
    return found


@functools.cache
def _english() -> dict[str, str]:
    """The shipped English source of the ``panel`` namespace: the fallback for an unusable override."""
    return json.loads((Path(i18n.__file__).parent / "panel" / "en.json").read_text(encoding="utf-8"))


def _text(tag: str, key: str) -> str:
    catalogs = i18n.current()
    panel = i18n.PANEL_NAMESPACE
    for source in (catalogs.messages.get(tag, {}), catalogs.fallback.get(tag, {}),
                   catalogs.messages[i18n.SOURCE_LANGUAGE]):
        value = source.get(panel, {}).get(key)
        if isinstance(value, str):
            return value if len(value) <= MAX_TEXT_CHARS else _english()[key]
    return _english()[key]


_HOLE = re.compile(r"\{(link|validity|recipient)\}")


def _fill(text: str, values: dict[str, str]) -> str:
    """One pass: a value is never scanned again, so a value cannot add a hole."""
    return _HOLE.sub(lambda m: values.get(m[1], m[0]), text)


def _plain_ok(body: str) -> bool:
    """D12: ``{link}`` exactly once, on a line of its own."""
    return body.count("{link}") == 1 and any(line.strip() == "{link}" for line in body.split("\n"))


def _size(template: str, values: dict[str, str]) -> int:
    """The exact UTF-8 size of the substitution, computed before any string is built (D7)."""
    size, at = 0, 0
    for match in _Template.pattern.finditer(template):
        size += len(template[at:match.start()].encode())
        size += 1 if match.group("escaped") else len(values[match.group("braced")].encode())
        at = match.end()
    return size + len(template[at:].encode())


def compose(kind: str, locale: str | None, base: str, token: str, recipient: str) -> Composed:
    """The mail in the recipient's language. The link keeps the token in the URL fragment, which a
    browser never sends to a server (D-ACCOUNT-4); it reaches the HTML only through ``${link}``."""
    tag = locale if locale in i18n.current().languages else i18n.SOURCE_LANGUAGE
    link = f"{base}/{'reset' if kind == 'reset' else 'invite'}#{token}"
    holes = {"validity": _text(tag, f"mail.{kind}.validity"), "recipient": recipient}
    words = {name: _fill(_text(tag, f"mail.{kind}.{name}"), holes) for name in _TEXT_KEYS}
    words |= {name: _fill(_text(tag, f"mail.{name}"), holes) for name in _SHARED_KEYS}
    body = _text(tag, f"mail.{kind}.body")
    if not _plain_ok(body):
        body = _english()[f"mail.{kind}.body"]
    text = _fill(body, {**holes, "link": link})
    if len(words["subject"].splitlines()) != 1:  # a header is one line; build_message would refuse it
        words["subject"] = _english()[f"mail.{kind}.subject"]
    values = {name: html.escape(value, quote=True)
              for name, value in {**words, **holes, "link": link, "lang": tag}.items()}
    for chosen in dict.fromkeys((layout(), builtin())):  # the built-in once when it is the layout
        if _size(chosen.html, values) <= MAX_RENDERED_BYTES:
            return Composed(subject=words["subject"], text=text,
                            html=_Template(chosen.html).substitute(values), logo=chosen.logo)
        _skipped(chosen.module, _TOO_LARGE)
    return Composed(subject=words["subject"], text=text, html=None, logo=None)
