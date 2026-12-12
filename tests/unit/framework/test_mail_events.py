"""framework/mail.send: exactly one of mail_send_after / mail_send_fail_after per call (D11, EVT-3)."""
# ruff: noqa: F811 (the smtp fixture is imported)
from __future__ import annotations

import dataclasses
import smtplib
import ssl

import pytest

from agento.framework import event_manager, mail
from agento.framework.mail import MailFailReason
from tests.unit.framework.test_mail import FakeSMTP, _relay, smtp  # noqa: F401 (fixture)


class Recorder:
    def __init__(self):
        self.events = []

    def dispatch(self, name, event):
        self.events.append((name, event))


@pytest.fixture
def events(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(event_manager, "get_event_manager", lambda: recorder)
    return recorder.events


def fail(monkeypatch, step: str, error: BaseException):
    def raise_(*_a, **_k):
        raise error

    monkeypatch.setattr(FakeSMTP, step, raise_)


def test_an_accepted_mail_dispatches_one_sent_event_with_ids_only(smtp, events):
    mail.send(_relay(), "to@example.com", "S", "B", kind="account_invite", user_id=7)
    assert [name for name, _ in events] == ["mail_send_after"]
    payload = dataclasses.asdict(events[0][1])
    assert payload == {"kind": "account_invite", "user_id": 7}


@pytest.mark.parametrize(("step", "error", "reason"), [
    ("send_message", smtplib.SMTPRecipientsRefused({"to@example.com": (550, b"no")}), MailFailReason.REFUSED),
    ("send_message", smtplib.SMTPDataError(554, b"no"), MailFailReason.REFUSED),
    ("login", smtplib.SMTPAuthenticationError(535, b"bad"), MailFailReason.AUTH),
    ("starttls", ssl.SSLError("bad cert"), MailFailReason.TLS),
    ("starttls", smtplib.SMTPNotSupportedError("no STARTTLS"), MailFailReason.TLS),
    ("login", smtplib.SMTPNotSupportedError("no AUTH"), MailFailReason.AUTH),
    ("send_message", smtplib.SMTPNotSupportedError("no SMTPUTF8"), MailFailReason.REFUSED),
    ("send_message", TimeoutError("slow"), MailFailReason.CONNECT),
    ("send_message", smtplib.SMTPServerDisconnected("gone"), MailFailReason.CONNECT),
    ("send_message", RuntimeError("odd"), MailFailReason.OTHER),
])
def test_a_failure_before_acceptance_dispatches_one_fail_event_and_raises(smtp, events, monkeypatch, step, error, reason):
    fail(monkeypatch, step, error)
    with pytest.raises(type(error)):
        mail.send(_relay(), "to@example.com", "S", "B", kind="account_reset", user_id=3)
    assert [name for name, _ in events] == ["mail_send_fail_after"]
    assert dataclasses.asdict(events[0][1]) == {"kind": "account_reset", "user_id": 3, "reason": reason}


def test_a_connect_error_is_connect(events, monkeypatch):
    def refuse(*_a, **_k):
        raise smtplib.SMTPConnectError(421, b"busy")

    monkeypatch.setattr(mail.smtplib, "SMTP", refuse)
    with pytest.raises(smtplib.SMTPConnectError):
        mail.send(_relay(), "to@example.com", "S", "B")
    assert dataclasses.asdict(events[0][1])["reason"] == MailFailReason.CONNECT


def test_a_relay_that_refuses_login_and_quit_raises_the_login_error(smtp, events, monkeypatch):
    fail(monkeypatch, "login", smtplib.SMTPAuthenticationError(535, b"bad"))
    fail(monkeypatch, "quit", smtplib.SMTPServerDisconnected("gone"))
    with pytest.raises(smtplib.SMTPAuthenticationError):
        mail.send(_relay(), "to@example.com", "S", "B")
    assert [(n, e.reason) for n, e in events] == [("mail_send_fail_after", MailFailReason.AUTH)]


def test_a_quit_failure_after_acceptance_is_a_sent_mail(smtp, events, monkeypatch):
    fail(monkeypatch, "quit", smtplib.SMTPResponseException(500, b"odd"))
    mail.send(_relay(), "to@example.com", "S", "B")
    assert [name for name, _ in events] == ["mail_send_after"]


def test_the_payload_holds_no_address_and_no_text(smtp, events):
    mail.send(_relay(), "secret-person@example.com", "SUBJ", "BODY#tok", kind="other")
    assert not any(v in repr(events) for v in ("secret-person", "SUBJ", "BODY", "tok"))


def test_a_message_the_library_refuses_still_dispatches_one_fail_event(smtp, events):
    with pytest.raises(ValueError):
        mail.send(_relay(), "to@example.com", "S\nBcc: x@example.com", "B")
    assert [(n, e.reason) for n, e in events] == [("mail_send_fail_after", MailFailReason.OTHER)]


def test_a_quit_reply_other_than_221_is_logged_and_the_mail_is_sent(smtp, events, monkeypatch, caplog):
    monkeypatch.setattr(FakeSMTP, "quit", lambda self: (421, b"closing"))
    with caplog.at_level("INFO", logger=mail.__name__):
        mail.send(_relay(), "to@example.com", "S", "B")
    assert [name for name, _ in events] == ["mail_send_after"]
    assert any("QUIT with 421" in r.getMessage() for r in caplog.records)
