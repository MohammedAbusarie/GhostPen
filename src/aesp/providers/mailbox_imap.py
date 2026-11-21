"""Read-only IMAP mailbox: consume verification codes from a real inbox (alias / catch-all).

Disposable-mail domains are refused by target sites, so an account bank built on them is worthless.
The durable alternative is an address on a domain you control (or a provider alias) whose mail
lands in an inbox you can read — Gmail, Outlook, Fastmail, a self-hosted server.

This module reads that inbox over IMAP and extracts the verification code/link. It is read-only by
construction: only ``SEARCH`` and ``FETCH`` with ``BODY.PEEK`` (never marks mail as seen), and it
never deletes anything.

Failure modes
-------------
* ``E_AUTH`` — bad host/credentials (use an app password, never the account password).
* ``E_PROVIDER_UNAVAILABLE`` — connection or TLS failure.
* ``E_PROVIDER_UPSTREAM`` — no matching message inside the deadline.
"""

from __future__ import annotations

import contextlib
import email
import imaplib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from email.message import Message as EmailMessage
from typing import Any

from aesp.core.errors import AespError, ErrorCode

_CODE_PATTERNS = (
    r"https?://[^\s\"'<>]*(?:verif|confirm|activat|token|signup|sign-up)[^\s\"'<>]*",
    r"\b\d{6}\b",
    r"\b\d{4}[- ]\d{4}\b",
)

LinkExtractor = Callable[[str], str | None]


def extract_verification(text: str) -> str | None:
    """First plausible verification URL, else the first 6-digit code."""
    for pattern in _CODE_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0)
    return None


@dataclass(slots=True)
class ImapConfig:
    host: str
    username: str
    password: str
    port: int = 993
    mailbox: str = "INBOX"
    use_ssl: bool = True
    sender_hint: str | None = None
    subject_hint: str | None = None
    timeout_s: float = 30.0
    headers: dict[str, str] = field(default_factory=dict)


def _body_text(message: EmailMessage) -> str:
    """Flatten a message to text, preferring text/plain and stripping HTML tags."""
    parts: list[str] = []
    if message.is_multipart():
        for part in message.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                payload = part.get_payload(decode=True) or b""
                parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
            elif ctype == "text/html":
                payload = part.get_payload(decode=True) or b""
                html = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                parts.append(re.sub(r"<[^>]+>", " ", html))
    else:
        payload = message.get_payload(decode=True) or b""
        text = payload.decode(message.get_content_charset() or "utf-8", errors="replace")
        parts.append(re.sub(r"<[^>]+>", " ", text) if message.get_content_type() == "text/html" else text)
    return "\n".join(parts)


class ImapMailbox:
    """Polls a real inbox for one verification message."""

    def __init__(
        self,
        config: ImapConfig | Mapping[str, Any],
        *,
        connection_factory: Callable[[ImapConfig], Any] | None = None,
        extractor: LinkExtractor = extract_verification,
    ) -> None:
        if isinstance(config, Mapping):
            config = ImapConfig(**{k: v for k, v in config.items() if k in ImapConfig.__annotations__})
        self.config = config
        self._connect = connection_factory or self._default_connect
        self.extractor = extractor

    # -- connection --------------------------------------------------------------
    @staticmethod
    def _default_connect(config: ImapConfig) -> Any:
        try:
            conn = imaplib.IMAP4_SSL(config.host, config.port, timeout=config.timeout_s) if config.use_ssl else imaplib.IMAP4(config.host, config.port, timeout=config.timeout_s)
        except OSError as exc:
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE, f"IMAP connect failed: {exc}", details={"host": config.host}
            ) from exc
        try:
            conn.login(config.username, config.password)
        except imaplib.IMAP4.error as exc:
            raise AespError(
                ErrorCode.E_AUTH,
                "IMAP login failed (use an app password, not the account password)",
                details={"host": config.host, "username": config.username},
            ) from exc
        return conn

    # -- reading -----------------------------------------------------------------
    def _matches(self, subject: str, sender: str) -> bool:
        cfg = self.config
        subject_ok = not cfg.subject_hint or cfg.subject_hint.lower() in subject.lower()
        sender_ok = not cfg.sender_hint or cfg.sender_hint.lower() in sender.lower()
        return subject_ok and sender_ok

    def fetch_recent(self, limit: int = 10) -> list[tuple[str, str, str]]:
        """Return ``(subject, sender, text)`` for the most recent messages, unread state untouched."""
        conn = self._connect(self.config)
        try:
            status, _ = conn.select(self.config.mailbox, readonly=True)
            if status != "OK":
                raise AespError(ErrorCode.E_PROVIDER_UPSTREAM, f"cannot select mailbox {self.config.mailbox}")
            status, data = conn.search(None, "ALL")
            if status != "OK":
                raise AespError(ErrorCode.E_PROVIDER_UPSTREAM, "IMAP search failed")
            ids = (data[0] or b"").split()[-limit:]
            out: list[tuple[str, str, str]] = []
            for message_id in reversed(ids):
                status, raw = conn.fetch(message_id, "(BODY.PEEK[])")
                if status != "OK" or not raw or not isinstance(raw[0], tuple):
                    continue
                message = email.message_from_bytes(raw[0][1])
                out.append(
                    (
                        str(message.get("Subject", "")),
                        str(message.get("From", "")),
                        _body_text(message),
                    )
                )
            return out
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def wait_for_code(
        self,
        *,
        timeout_s: float = 180.0,
        poll_s: float = 5.0,
        attempts: int = 36,
    ) -> str:
        """Block until a matching verification code/link appears."""
        deadline = time.monotonic() + timeout_s
        for _ in range(attempts):
            for subject, sender, text in self.fetch_recent():
                if not self._matches(subject, sender):
                    continue
                target = self.extractor(text)
                if target:
                    return target
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_s)
        raise AespError(
            ErrorCode.E_PROVIDER_UPSTREAM,
            "no verification message arrived before the deadline",
            details={"mailbox": self.config.username, "timeout_s": timeout_s},
            retryable=True,
        )
