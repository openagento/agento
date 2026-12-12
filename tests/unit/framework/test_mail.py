"""framework/mail: relay selection, TLS policy, mailbox check, slots, public_url (SEC-9, CODE-8)."""
from __future__ import annotations

import logging
import smtplib
import ssl
import threading
import time
from typing import ClassVar

import pytest

from agento.framework import mail
from agento.framework.mail import Relay

CORE_SCHEMA = {
    "smtp_host": {"legacy_paths": ["old/alerts/smtp_host"]},
    "smtp_port": {"legacy_paths": ["old/alerts/smtp_port"]},
    "smtp_user": {"legacy_paths": ["old/alerts/smtp_user"]},
    "smtp_pass": {"legacy_paths": ["old/alerts/smtp_password"]},
    "smtp_from": {"legacy_paths": ["old/alerts/smtp_from"]},
    "smtp_reply_to": {},
}


class _Manifest:
    name = "core"
    config = CORE_SCHEMA


@pytest.fixture(autouse=True)
def _schema(monkeypatch):
    monkeypatch.setattr(mail, "get_manifests", lambda: [_Manifest()])


def _configs(core=None, old=None):
    data = {"core": core or {}, "old": old or {}}
    return lambda name: data.get(name, {})


LEGACY = {
    "alerts/smtp_host": "legacy.example.com", "alerts/smtp_port": 25, "alerts/smtp_user": "legacy-user",
    "alerts/smtp_password": "legacy-pass", "alerts/smtp_from": "legacy@example.com",
}


class TestRelaySelection:
    def test_core_host_wins_and_every_field_comes_from_core(self):
        relay = mail.load_relay(_configs(
            core={"smtp_host": "core.example.com", "smtp_port": 587, "smtp_from": "core@example.com"}, old=LEGACY,
        ))
        assert relay == Relay(host="core.example.com", port=587, user="", password="",
                              from_addr="core@example.com", reply_to="", legacy=False)

    def test_core_host_never_borrows_legacy_credentials(self):
        relay = mail.load_relay(_configs(core={"smtp_host": "core.example.com"}, old=LEGACY))
        assert (relay.user, relay.password, relay.from_addr) == ("", "", "")
        assert relay.port == 587

    def test_without_core_host_every_field_is_legacy(self):
        relay = mail.load_relay(_configs(core={"smtp_port": 587, "smtp_user": "core-user"}, old=LEGACY))
        assert relay == Relay(host="legacy.example.com", port=25, user="legacy-user", password="legacy-pass",
                              from_addr="legacy@example.com", reply_to="", legacy=True)

    def test_a_missing_from_falls_back_to_the_user(self):
        relay = mail.load_relay(_configs(core={"smtp_host": "h.example.com", "smtp_user": "u@example.com"}))
        assert relay.from_addr == "u@example.com"

    def test_no_host_anywhere_is_not_configured(self):
        assert mail.load_relay(_configs()) is None

    @pytest.mark.parametrize("port", ["0", "-1", "65536", "99999", "587.5", "x"])
    def test_a_port_outside_1_to_65535_is_not_configured(self, port):
        assert mail.load_relay(_configs(core={"smtp_host": "h.example.com", "smtp_port": port})) is None

    @pytest.mark.parametrize("port", ["1", "65535"])
    def test_the_ends_of_the_port_range_are_configured(self, port):
        assert mail.load_relay(_configs(core={"smtp_host": "h.example.com", "smtp_port": port})).port == int(port)

    def test_a_port_that_is_not_a_number_is_not_configured(self):
        assert mail.load_relay(_configs(core={"smtp_host": "h.example.com", "smtp_port": "x"})) is None


class FakeSMTP:
    """Fails where a real server fails: STARTTLS without the extension, AUTH before TLS, send before AUTH."""

    log: ClassVar[list] = []
    offers_starttls = True
    needs_login = True

    def __init__(self, host, port=0, timeout=None, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.implicit_tls = context is not None
        self.tls = self.implicit_tls
        self.logged_in = False
        FakeSMTP.log.append(("connect", host, port, timeout, type(self).__name__))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def quit(self):
        return (221, b"Bye")

    def close(self):
        pass

    def starttls(self, *, context=None):
        if not type(self).offers_starttls:
            raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
        self.tls, self.context = True, context
        FakeSMTP.log.append(("starttls", context))

    def login(self, user, password):
        if not self.tls:
            raise smtplib.SMTPAuthenticationError(530, b"Must issue a STARTTLS command first")
        self.logged_in = True
        FakeSMTP.log.append(("login", user))

    def send_message(self, msg):
        if self.needs_login and not self.logged_in and self.user_expected:
            raise smtplib.SMTPSenderRefused(530, b"Authentication required", msg["From"])
        FakeSMTP.log.append(("send", msg))

    user_expected = True


class FakeSMTPSSL(FakeSMTP):
    def __init__(self, host, port=0, timeout=None, context=None):
        super().__init__(host, port, timeout, context)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.log = []
    FakeSMTP.offers_starttls = True
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTPSSL)
    return FakeSMTP


def _relay(**kw):
    base = dict(host="smtp.example.com", port=587, user="u", password="p", from_addr="from@example.com",
                reply_to="", legacy=False)
    return Relay(**{**base, **kw})


def _kinds():
    return [entry[0] for entry in FakeSMTP.log]


class TestTransport:
    def test_starttls_uses_a_verifying_context_then_login_then_send(self, smtp):
        mail.send(_relay(reply_to="r@example.com"), "to@example.com", "S", "B")
        assert _kinds() == ["connect", "starttls", "login", "send"]
        context = FakeSMTP.log[1][1]
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        msg = FakeSMTP.log[-1][1]
        assert (msg["From"], msg["To"], msg["Subject"], msg["Reply-To"]) == (
            "from@example.com", "to@example.com", "S", "r@example.com")
        assert msg.get_content().strip() == "B"
        assert FakeSMTP.log[0][3] == 10.0

    def test_port_465_is_implicit_tls_with_a_verifying_context(self, smtp):
        mail.send(_relay(port=465), "to@example.com", "S", "B")
        assert FakeSMTP.log[0][4] == "FakeSMTPSSL"
        assert "starttls" not in _kinds()
        assert _kinds()[-2:] == ["login", "send"]

    def test_a_relay_with_no_starttls_fails_closed_before_login_and_send(self, smtp):
        FakeSMTP.offers_starttls = False
        with pytest.raises(smtplib.SMTPNotSupportedError):
            mail.send(_relay(), "to@example.com", "S", "B")
        assert "login" not in _kinds() and "send" not in _kinds()

    def test_plain_is_allowed_only_when_the_caller_opts_out(self, smtp):
        FakeSMTP.needs_login = False
        try:
            mail.send(_relay(user="", legacy=True), "to@example.com", "S", "B", require_tls=False)
        finally:
            FakeSMTP.needs_login = True
        assert _kinds() == ["connect", "send"]

    def test_a_send_failure_propagates(self, smtp, monkeypatch):
        monkeypatch.setattr(FakeSMTP, "send_message", lambda self, m: (_ for _ in ()).throw(OSError("boom")))
        with pytest.raises(OSError, match="boom"):
            mail.send(_relay(), "to@example.com", "S", "B")


@pytest.mark.parametrize("good", ["a@example.com", "first.last+tag@sub.example.co.uk", "x_y@a-b.example.org"])
def test_valid_mailbox_accepts_one_plain_address(good):
    assert mail.valid_mailbox(good) is True


@pytest.mark.parametrize("bad", [
    "a@@b.com", "a@b@c.com", "a b@example.com", "a@exa mple.com", "a@example.com,b@example.com",
    "a@example.com\r\nBcc: x@example.com", "a@example.com\n", "a@localhost", "@example.com", "a@",
    "a@.example.com", "a@example..com", ".a@example.com", "a.@example.com", "Name <a@example.com>",
    "a" * 190 + "@example.com", "", None, 5,
])
def test_valid_mailbox_refuses_everything_else(bad):
    assert mail.valid_mailbox(bad) is False


class TestSlots:
    def test_only_the_limit_is_granted_under_concurrency(self):
        granted, lock = [], threading.Lock()
        start = threading.Barrier(150)

        def grab():
            start.wait()
            slot = mail.reserve()
            if slot is not None:
                with lock:
                    granted.append(slot)

        threads = [threading.Thread(target=grab) for _ in range(150)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        try:
            assert len(granted) == mail.MAX_QUEUED == 100
            assert mail.reserve() is None
        finally:
            for slot in granted:
                slot.release()
        again = mail.reserve()
        assert again is not None
        again.release()

    def test_release_is_idempotent(self):
        slots = [mail.reserve() for _ in range(mail.MAX_QUEUED)]
        slots[0].release()
        slots[0].release()
        extra = mail.reserve()
        assert extra is not None and mail.reserve() is None
        for slot in [*slots[1:], extra]:
            slot.release()

    def test_submit_runs_the_job_and_frees_the_slot(self):
        done = threading.Event()
        slot = mail.reserve()
        slot.submit(done.set)
        assert done.wait(2)
        deadline = time.monotonic() + 2
        held = [mail.reserve() for _ in range(mail.MAX_QUEUED)]
        while None in held and time.monotonic() < deadline:
            time.sleep(0.01)
            held = [s for s in held if s] + [mail.reserve() for _ in range(held.count(None))]
        assert None not in held
        for s in held:
            s.release()

    def test_a_failed_job_is_logged_by_class_only(self, caplog):
        done = threading.Event()

        def boom():
            try:
                raise RuntimeError("secret-token to a@example.com")
            finally:
                done.set()

        with caplog.at_level(logging.WARNING, logger=mail.logger.name):
            mail.reserve().submit(boom)
            assert done.wait(2)
            deadline = time.monotonic() + 2
            while not caplog.records and time.monotonic() < deadline:
                time.sleep(0.01)
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "RuntimeError" in text
        assert "secret-token" not in text and "a@example.com" not in text
        assert all(r.exc_info is None for r in caplog.records)

    def test_at_most_two_jobs_run_at_once(self):
        running, peak, lock, finished = 0, 0, threading.Lock(), threading.Semaphore(0)

        def job():
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.05)
            with lock:
                running -= 1
            finished.release()

        for _ in range(6):
            mail.reserve().submit(job)
        for _ in range(6):
            assert finished.acquire(timeout=5)
        assert peak == 2


class TestPublicUrl:
    @pytest.mark.parametrize("value,expected", [
        ("https://panel.example.com", "https://panel.example.com"),
        ("https://panel.example.com/", "https://panel.example.com"),
        ("https://panel.example.com:8444", "https://panel.example.com:8444"),
    ])
    def test_an_https_origin_is_returned(self, monkeypatch, value, expected):
        monkeypatch.setattr(mail, "get_module_config", _configs(core={"public_url": value}))
        assert mail.public_url() == expected

    @pytest.mark.parametrize("value", [
        "", None, "http://panel.example.com", "panel.example.com", "ftp://x.example.com",
        "https://", "https://u:p@panel.example.com", "https://panel.example.com/app",
        "https://panel.example.com/?a=1", "https://panel.example.com/#x", "javascript:alert(1)",
    ])
    def test_anything_else_is_refused(self, monkeypatch, value):
        monkeypatch.setattr(mail, "get_module_config", _configs(core={"public_url": value}))
        assert mail.public_url() is None


class TestAccountConfigIsReadPerField:
    """SEC-2: the sign-in page and the send path resolve only the fields of the selected relay."""

    @staticmethod
    def _record(monkeypatch, values: dict, boom: bool = False):
        from agento.framework import config_resolver

        asked: list[tuple[str, str]] = []

        def resolve(module, field, schema, defaults, overrides, strict=False):
            if boom:
                raise RuntimeError("cannot decrypt")
            asked.append((module, field))
            return config_resolver.ResolvedValue(value=values.get((module, field)), source="env")

        monkeypatch.setattr(config_resolver, "resolve_field", resolve)
        monkeypatch.setattr(config_resolver, "load_db_overrides", lambda conn, strict=False: {})
        return asked

    def test_readiness_reads_no_secret(self, monkeypatch):
        asked = self._record(monkeypatch, {("core", "smtp_host"): "h.example.com",
                                           ("core", "smtp_from"): "noreply@example.com",
                                           ("core", "public_url"): "https://panel.example.com"})
        assert mail.account_ready(None, "https://panel.example.com") is True
        assert set(asked) == {("core", "smtp_host"), ("core", "smtp_port"), ("core", "public_url"),
                              ("core", "smtp_user"), ("core", "smtp_from"), ("core", "smtp_reply_to")}

    def test_the_core_relay_never_reads_the_legacy_module(self, monkeypatch):
        asked = self._record(monkeypatch, {("core", "smtp_host"): "h.example.com",
                                           ("core", "smtp_from"): "noreply@example.com",
                                           ("core", "public_url"): "https://panel.example.com"})
        relay, base = mail.account_setup(None, "https://panel.example.com")
        assert (relay.host, base) == ("h.example.com", "https://panel.example.com")
        assert {module for module, _ in asked} == {"core"}

    def test_the_legacy_relay_reads_only_its_own_fields(self, monkeypatch):
        asked = self._record(monkeypatch, {("app_monitor", "alerts/smtp_host"): "old.example.com",
                                           ("app_monitor", "alerts/smtp_from"): "alerts@example.com",
                                           ("core", "public_url"): "https://panel.example.com"})
        assert mail.account_ready(None, "https://panel.example.com") is True
        assert ("app_monitor", "alerts/smtp_password") not in asked and ("core", "smtp_pass") not in asked

    def test_a_config_that_cannot_be_read_raises_for_the_caller_to_fail_closed(self, monkeypatch):
        self._record(monkeypatch, {}, boom=True)
        with pytest.raises(RuntimeError):
            mail.account_setup(None, "https://panel.example.com")


@pytest.mark.parametrize("from_addr, reply_to, ok", [
    ("noreply@example.com", "", True),
    ("Agento <noreply@example.com>", "help@example.com", True),
    ("noreply@example.com\r\nBcc: x@example.com", "", False),
    ("noreply@example.com", "a@example.com\nBcc: x@example.com", False),
    ("a@example.com, b@example.com", "", False),
    ("Name\u2028x <noreply@example.com>", "", False),   # EmailMessage refuses these display names
    ("Name\u2029 <noreply@example.com>", "", False),
    ("a\u0085b <noreply@example.com>", "", False),
    ("noreply@example.com", "Name\u2028 <a@example.com>", False),
    ("not-a-mailbox", "", False),
    ("", "", False),
    ("noreply@example.com", "nope", False),
])
def test_the_sender_headers_of_an_account_mail_are_checked_before_sending(from_addr, reply_to, ok):
    assert mail.sender_valid(from_addr, reply_to) is ok


def test_readiness_builds_the_headers_with_the_function_send_uses():
    """One builder: what it refuses, readiness refuses (SEC-9)."""
    for bad in ("Name\u2028x <noreply@example.com>", "a\u0085b <noreply@example.com>"):
        with pytest.raises(ValueError):
            mail.build_message(bad, "", "to@example.com", "s", "b")
        assert mail.sender_valid(bad, "") is False
