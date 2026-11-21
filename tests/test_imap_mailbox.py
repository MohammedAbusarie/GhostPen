"""IMAP mailbox provider: parsing, read-only discipline, and failure mapping."""

from __future__ import annotations

import email
import imaplib
from typing import Any

import pytest

from aesp.core.errors import AespError, ErrorCode
from aesp.providers.mailbox_imap import ImapConfig, ImapMailbox, extract_verification


def _message(subject: str, sender: str, body: str) -> bytes:
    return (
        f"From: {sender}\r\n"
        f"To: you@example.test\r\n"
        f"Subject: {subject}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"\r\n{body}\r\n"
    ).encode()


class FakeImap:
    """Minimal stand-in for imaplib.IMAP4_SSL, including the mutating calls we must never make."""

    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages
        self.calls: list[str] = []
        self.logged_in: tuple[str, str] | None = None
        self.selected_readonly: bool | None = None

    def login(self, user: str, password: str) -> None:
        self.calls.append("login")
        if password == "wrong":
            import imaplib

            raise imaplib.IMAP4.error("invalid credentials")
        self.logged_in = (user, password)

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.calls.append(f"select:{mailbox}:{readonly}")
        self.selected_readonly = readonly
        return "OK", [b"1"]

    def search(self, charset: Any, criterion: str) -> tuple[str, list[bytes]]:
        self.calls.append(f"search:{criterion}")
        ids = b" ".join(str(i + 1).encode() for i in range(len(self.messages)))
        return "OK", [ids]

    def fetch(self, message_id: bytes, spec: str) -> tuple[str, list[Any]]:
        self.calls.append(f"fetch:{spec}")
        assert "PEEK" in spec, "must never mark mail as read"
        index = int(message_id) - 1
        return "OK", [(b"1 (BODY[])", self.messages[index])]

    def logout(self) -> None:
        self.calls.append("logout")

    def store(self, *args: Any) -> None:  # pragma: no cover - guard
        raise AssertionError("IMAPMailbox must not mutate the mailbox")

    def expunge(self) -> None:  # pragma: no cover - guard
        raise AssertionError("IMAPMailbox must not delete mail")


def _config(**overrides: Any) -> ImapConfig:
    base = dict(host="imap.test", username="alias@yourdomain.test", password="app-password")
    base.update(overrides)
    return ImapConfig(**base)


def test_extract_prefers_link_then_code() -> None:
    assert extract_verification("Confirm: https://x.test/verify?token=abc") == "https://x.test/verify?token=abc"
    assert extract_verification("Your code is 483920, valid 10 min") == "483920"
    assert extract_verification("nothing useful here") is None


def test_reads_recent_messages_without_marking_them_read() -> None:
    fake = FakeImap([_message("Verify your email", "no-reply@humanizer.test", "code 112233")])
    mailbox = ImapMailbox(_config(), connection_factory=lambda cfg: fake)
    rows = mailbox.fetch_recent(limit=5)
    assert rows and rows[0][0] == "Verify your email"
    assert "112233" in rows[0][2]
    assert fake.selected_readonly is True
    assert "fetch:(BODY.PEEK[])" in fake.calls
    assert "logout" in fake.calls


def test_wait_for_code_returns_the_code() -> None:
    fake = FakeImap([_message("Your code", "no-reply@humanizer.test", "Use 778899 to continue")])
    mailbox = ImapMailbox(_config(), connection_factory=lambda cfg: fake)
    assert mailbox.wait_for_code(timeout_s=1, poll_s=0.01, attempts=2) == "778899"


def test_hint_filters_ignore_unrelated_mail() -> None:
    fake = FakeImap(
        [
            _message("Newsletter", "promo@shop.test", "code 000000"),
            _message("Verify", "no-reply@humanizer.test", "code 445566"),
        ]
    )
    mailbox = ImapMailbox(
        _config(sender_hint="humanizer.test", subject_hint="verify"),
        connection_factory=lambda cfg: fake,
    )
    assert mailbox.wait_for_code(timeout_s=1, poll_s=0.01, attempts=2) == "445566"


def test_missing_message_raises_retryable_error() -> None:
    mailbox = ImapMailbox(_config(), connection_factory=lambda cfg: FakeImap([]))
    with pytest.raises(AespError) as exc:
        mailbox.wait_for_code(timeout_s=0.05, poll_s=0.01, attempts=1)
    assert exc.value.code is ErrorCode.E_PROVIDER_UPSTREAM
    assert exc.value.retryable is True


def test_bad_password_maps_to_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected login must surface as E_AUTH, not as an imaplib exception leaking upward."""

    class RejectingImap(FakeImap):
        def __init__(self) -> None:
            super().__init__([])

    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda host, port, timeout=None: RejectingImap())
    monkeypatch.setattr(RejectingImap, "login", lambda self, u, p: (_ for _ in ()).throw(imaplib.IMAP4.error("invalid credentials")))
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda host, port, timeout=None: _Rejecting())
    mailbox = ImapMailbox(_config())
    with pytest.raises(AespError) as exc:
        mailbox.fetch_recent()
    assert exc.value.code is ErrorCode.E_AUTH


class _Rejecting(FakeImap):
    def __init__(self) -> None:
        super().__init__([])

    def login(self, user: str, password: str) -> None:
        raise imaplib.IMAP4.error("invalid credentials")


def test_html_only_message_is_flattened() -> None:
    raw = (
        b"From: no-reply@humanizer.test\r\nSubject: Verify\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><body><p>Your code: <b>909090</b></p></body></html>\r\n"
    )
    fake = FakeImap([raw])
    mailbox = ImapMailbox(_config(), connection_factory=lambda cfg: fake)
    assert mailbox.wait_for_code(timeout_s=1, poll_s=0.01, attempts=2) == "909090"


def test_message_parsing_ignores_attachments_but_keeps_text() -> None:
    raw = (
        b"From: x@y.test\r\nSubject: Verify\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\ncode 123123\r\n"
        b"--b\r\nContent-Type: application/pdf; name=a.pdf\r\nContent-Transfer-Encoding: base64\r\n\r\nAAAA\r\n--b--\r\n"
    )
    from aesp.providers.mailbox_imap import _body_text

    assert "123123" in _body_text(email.message_from_bytes(raw))
