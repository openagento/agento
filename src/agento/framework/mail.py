"""Outbound mail from the trusted backend (``web``, ``cron``): one relay, one TLS policy.

The relay is ``core/smtp_*``. When ``core/smtp_host`` is empty, the whole relay comes from the
legacy paths that the ``core`` ``system.json`` declares in ``legacy_paths`` (CODE-5). The two
sources are never mixed (SEC-9). Mail uses the stdlib only, so tests can replace ``smtplib``.
"""
from __future__ import annotations

import contextlib
import functools
import logging
import re
import smtplib
import ssl
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import getaddresses
from enum import StrEnum
from urllib.parse import urlsplit

from .bootstrap import get_manifests, get_module_config

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
IMPLICIT_TLS_PORT = 465
DEFAULT_PORT = 587
WORKERS = 2
MAX_QUEUED = 100
MAX_MAILBOX_LENGTH = 191

_CORE = "core"


@dataclass(frozen=True)
class Relay:
    host: str
    port: int
    user: str
    password: str
    from_addr: str
    reply_to: str
    legacy: bool


def _core_schema() -> dict:
    for manifest in get_manifests():
        if manifest.name == _CORE:
            return manifest.config
    return {}


def _legacy_value(field: str, get_config: Callable[[str], dict], schema: dict | None = None):
    paths = ((_core_schema() if schema is None else schema).get(field) or {}).get("legacy_paths") or ()
    for path in paths:
        module, _, key = path.partition("/")
        value = get_config(module).get(key)
        if value not in (None, ""):
            return value
    return None


def _reader(get_config: Callable[[str], dict], schema: dict | None):
    """``read(field)`` of the selected relay: all of ``core`` when ``core/smtp_host`` is set, all of
    the legacy paths when it is not. The two are never mixed (SEC-9)."""
    core = get_config(_CORE)
    legacy = not str(core.get("smtp_host") or "").strip()

    def read(field):
        return _legacy_value(field, get_config, schema) if legacy else core.get(field)

    return read, legacy


def _host_port(read) -> tuple[str, int] | None:
    host = str(read("smtp_host") or "").strip()
    if not host:
        return None
    raw = read("smtp_port")
    try:
        # only an ABSENT port defaults; a stored 0 is refused by the range check (PLN-3)
        port = DEFAULT_PORT if raw is None or str(raw).strip() == "" else int(raw)
    except (TypeError, ValueError):
        return None
    return (host, port) if 0 < port < 65536 else None


def load_relay(get_config: Callable[[str], dict] | None = None, schema: dict | None = None) -> Relay | None:
    """The one complete relay, or None when no host is set or the port is not a number.

    ``schema`` is the ``core`` field schema; a process that ran ``bootstrap()`` can leave it out."""
    read, legacy = _reader(get_config or get_module_config, schema)
    found = _host_port(read)
    if found is None:
        return None
    host, port = found
    user = str(read("smtp_user") or "")
    return Relay(
        host=host, port=port, user=user, password=str(read("smtp_pass") or ""),
        from_addr=str(read("smtp_from") or "") or user, reply_to=str(read("smtp_reply_to") or ""),
        legacy=legacy,
    )


def build_message(from_addr: str, reply_to: str, to: str, subject: str, body: str, *,
                  html: str | None = None, related: tuple[bytes, str] | None = None) -> EmailMessage:
    """The one place the headers are built: ``send`` and the readiness check both use it, so a header
    ``EmailMessage`` refuses is refused before a token is touched, not after (SEC-9). Raises ValueError.

    With ``html`` the mail is ``multipart/alternative`` (the text first); ``related`` is
    ``(image bytes, image subtype)``, attached to the HTML part as ``Content-ID: <logo>``."""
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype="html")
        if related is not None:
            data, subtype = related
            msg.get_payload()[1].add_related(data, maintype="image", subtype=subtype, cid="<logo>")
    return msg


class MailFailReason(StrEnum):
    """Why the relay did not accept a mail: the closed set ``mail_send_fail_after`` carries (EVT-3)."""

    AUTH = "auth"
    TLS = "tls"
    REFUSED = "refused"
    CONNECT = "connect"
    OTHER = "other"


def fail_reason(error: BaseException, stage: str = "send") -> MailFailReason:
    """``stage`` is the step that raised (``tls``, ``auth``, ``send``): ``SMTPNotSupportedError`` is
    a missing STARTTLS at ``tls``, a missing AUTH at ``auth`` and a refused message at ``send``
    (no SMTPUTF8). Order matters below: ``SSLError``
    is an ``OSError``, and the SMTP errors are too."""
    if isinstance(error, smtplib.SMTPNotSupportedError):  # what is missing depends on the step
        return {"tls": MailFailReason.TLS, "auth": MailFailReason.AUTH}.get(stage, MailFailReason.REFUSED)
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return MailFailReason.AUTH
    if isinstance(error, ssl.SSLError):
        return MailFailReason.TLS
    if isinstance(error, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError)):
        return MailFailReason.REFUSED
    if isinstance(error, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, OSError)):
        return MailFailReason.CONNECT
    return MailFailReason.OTHER


def send(relay: Relay, to: str, subject: str, body: str, *, require_tls: bool = True,
         html: str | None = None, related: tuple[bytes, str] | None = None,
         kind: str = "other", user_id: int | None = None) -> None:
    """Send a mail. Raises on any failure before the relay accepted it.

    ``require_tls`` (default): a verified TLS channel, and a relay that offers none is refused
    before login or send. ``False`` is for the legacy alert relay whose operator turned TLS off.

    Dispatches exactly one of ``mail_send_after`` (the relay accepted the message) and
    ``mail_send_fail_after`` (it did not). Closing the connection is separate: a failed ``QUIT``
    is logged and never changes the outcome or hides the delivery error.
    """
    from .event_manager import get_event_manager
    from .events import MailSendFailedEvent, MailSentEvent

    client = None
    stage = "send"
    try:
        # Inside the try: a message the library refuses (a header with a line break) is a
        # failure with its one event too.
        msg = build_message(relay.from_addr, relay.reply_to, to, subject, body, html=html, related=related)
        context = ssl.create_default_context() if require_tls else None
        if require_tls and relay.port == IMPLICIT_TLS_PORT:
            client = smtplib.SMTP_SSL(relay.host, relay.port, timeout=TIMEOUT_SECONDS, context=context)
        else:
            client = smtplib.SMTP(relay.host, relay.port, timeout=TIMEOUT_SECONDS)
        if require_tls and relay.port != IMPLICIT_TLS_PORT:
            stage = "tls"
            client.starttls(context=context)  # raises SMTPNotSupportedError when the relay offers none
        if relay.user:
            stage = "auth"
            client.login(relay.user, relay.password)  # SMTPNotSupportedError when the relay offers no AUTH
        stage = "send"
        client.send_message(msg)
    except Exception as error:
        get_event_manager().dispatch("mail_send_fail_after", MailSendFailedEvent(
            kind=kind, user_id=user_id, reason=fail_reason(error, stage)))
        raise
    finally:
        if client is not None:
            _close(client)
    get_event_manager().dispatch("mail_send_after", MailSentEvent(kind=kind, user_id=user_id))


def _close(client) -> None:
    try:
        code, _ = client.quit()
        if code != 221:
            logger.info("mail connection close: the relay answered QUIT with %s", code)
    except Exception as error:
        logger.info("mail connection close failed: %s", type(error).__name__)
        with contextlib.suppress(Exception):
            client.close()


_ATEXT = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_MAILBOX = re.compile(rf"{_ATEXT}(?:\.{_ATEXT})*@{_LABEL}(?:\.{_LABEL})+")


def valid_mailbox(value: object) -> bool:
    """Exactly one plain ``local@dotted.domain`` mailbox: no name part, list, comment or line break."""
    return isinstance(value, str) and len(value) <= MAX_MAILBOX_LENGTH and _MAILBOX.fullmatch(value) is not None


def public_url(get_config: Callable[[str], dict] | None = None, *, trusted: str | None = None) -> str | None:
    """``core/public_url`` as an https origin with no trailing slash, or None (SEC-9).

    With ``trusted`` (the panel origin the proxy serves), any other origin gives None: a link in
    a mail must lead to the panel the operator runs and nowhere else."""
    raw = (get_config or get_module_config)(_CORE).get("public_url")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parts = urlsplit(raw.strip())
        _ = parts.port  # raises ValueError on a bad port
    except ValueError:
        return None
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        return None
    origin = f"https://{parts.netloc}"
    return origin if trusted is None or origin == trusted.rstrip("/") else None


@functools.cache
def _enabled_modules() -> list:
    """The enabled modules, read once: ``web`` runs no ``bootstrap()`` and restarts on ``module:enable``."""
    from .bootstrap import CORE_MODULES_DIR, USER_MODULES_DIR
    from .module_discovery import scan_all_modules
    from .module_status import filter_enabled

    return filter_enabled(scan_all_modules(CORE_MODULES_DIR, USER_MODULES_DIR))


class _Fields:
    """One module's config where a field is resolved (ENV, DB, ``config.json``) only when it is asked
    for, so a secret that no mail needs is never decrypted (SEC-2). ``web`` has no bootstrapped registry."""

    def __init__(self, manifest, overrides: dict) -> None:
        self._manifest, self._overrides = manifest, overrides

    def get(self, key: str, default=None):
        from .config_resolver import read_config_defaults, resolve_field

        schema = self._manifest.config.get(key)
        if schema is None:
            return default
        value = resolve_field(self._manifest.name, key, schema, read_config_defaults(self._manifest.path, strict=True),
                              self._overrides, strict=True).value
        return default if value is None else value


def _lazy_config(conn) -> tuple[Callable[[str], dict], dict]:
    from .config_resolver import load_db_overrides

    modules = {m.name: m for m in _enabled_modules() if m.config}
    overrides = load_db_overrides(conn, strict=True)
    schema = modules[_CORE].config if _CORE in modules else {}
    return (lambda name: _Fields(modules[name], overrides) if name in modules else {}), schema


def sender_valid(from_addr: str, reply_to: str) -> bool:
    """The sender headers of an account mail: one address each, no control character, a plain mailbox
    behind any display name. The reply-to may be empty. Checked before a token is touched (SEC-9)."""
    def one(value: str) -> bool:
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            return False
        found = getaddresses([value])
        return len(found) == 1 and valid_mailbox(found[0][1])

    if not (one(from_addr) and (not reply_to or one(reply_to))):
        return False
    try:
        build_message(from_addr, reply_to, "to@example.com", "s", "b").as_bytes()
    except (ValueError, TypeError, LookupError):  # what the header policy raises for a header it refuses
        return False
    return True


def account_ready(conn, panel_origin: str) -> bool:
    """Can a mail with a link be sent? Reads the host, port, public URL and the sender headers, never a
    password, so the anonymous sign-in page decrypts no secret (SEC-2)."""
    get_config, schema = _lazy_config(conn)
    read, _ = _reader(get_config, schema)
    user = str(read("smtp_user") or "")
    return (_host_port(read) is not None and public_url(get_config, trusted=panel_origin) is not None
            and sender_valid(str(read("smtp_from") or "") or user, str(read("smtp_reply_to") or "")))


def account_setup(conn, panel_origin: str) -> tuple[Relay, str] | None:
    """``(relay, public origin)`` for a mail that carries a link, or None: no relay, or a
    ``core/public_url`` that is not the panel origin. Only the fields of the selected relay are read;
    a config that cannot be read raises, and the caller fails closed."""
    get_config, schema = _lazy_config(conn)
    relay = load_relay(get_config, schema)
    base = public_url(get_config, trusted=panel_origin)
    ok = relay is not None and base is not None and sender_valid(relay.from_addr, relay.reply_to)
    return (relay, base) if ok else None


_SLOTS = threading.BoundedSemaphore(MAX_QUEUED)
_POOL: ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="mail")
        return _POOL


class Slot:
    """One place in the mail queue. ``release()`` is safe to call twice."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held = True

    def release(self) -> None:
        with self._lock:
            held, self._held = self._held, False
        if held:
            _SLOTS.release()

    def submit(self, job: Callable[[], None]) -> None:
        """Run ``job`` on the pool and free the slot after it. A failure goes to the log by class only."""
        try:
            _pool().submit(self._run, job)
        except BaseException:
            self.release()
            raise

    def _run(self, job: Callable[[], None]) -> None:
        try:
            job()
        except Exception as error:
            logger.warning("mail job failed: %s", type(error).__name__)
        finally:
            self.release()


def reserve() -> Slot | None:
    """A queue place, or None when ``MAX_QUEUED`` are taken. Reserve before the transaction."""
    return Slot() if _SLOTS.acquire(blocking=False) else None
