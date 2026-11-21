"""Disposable-mailbox provisioner (config-driven, browser-parity HTTP).

A trial identity needs an address that can receive a verification link and then be thrown away.
This module speaks the temp-mail provider's own AJAX contract:

    POST {getEmailAddress}  {cf_token}            → { address, recovery_key? , ... }
    POST {getInbox}                                → { messages: [ {id, subject, from, body?} ] }
    GET  {email}?id={n}                            → one message body
    POST {moreMinutes}                             → extends the mailbox lifetime
    POST {deleteEmailAddress}                      → destroys it

Every endpoint comes from the provider row / mailbox config, so a vendor change is a data change.
The service is Cloudflare-Turnstile protected: a token must come from a real browser. The
provisioner therefore takes an injected ``token_provider`` — a Playwright session, a human paste,
or a solver — and fails with a precise error when no token is available. It never pretends to solve
a challenge.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import string
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from aesp.core.errors import AespError, ErrorCode, UnsupportedCapabilityError
from aesp.core.ids import new_id

TokenProvider = Callable[[str], Awaitable[str] | str]

_VERIFY_PATTERNS = (
    r"https?://[^\s\"'<>]*(?:verif|confirm|activat|token|signup|sign-up|welcome)[^\s\"'<>]*",
    r"https?://[^\s\"'<>]+",
    r"\b\d{6}\b",
)

#: Markers a challenge-protected mailbox provider puts in its *fake* answer to a bot.
#: Observed verbatim from a live response: ``address`` ends in ``.ip_logged``, ``recovery_key`` is
#: ``URNEXT_JOB_IS_WAITING_FOR_YOU``, ``id`` is ``31313131`` and ``creation_time`` is ``0``.
_DECOY_MARKERS = (".ip_logged", "bot", "never.gonna", "ip_logged")


def _looks_like_decoy(address: str, data: Any) -> bool:
    """True when the provider answered with a decoy instead of a real mailbox."""
    text = str(address).lower()
    if any(marker in text for marker in _DECOY_MARKERS):
        return True
    if isinstance(data, Mapping):
        recovery = str(data.get("recover_key") or data.get("recovery_key") or "").lower()
        if "urnext" in recovery or "job" in recovery:
            return True
        if str(data.get("creation_time", "")).strip() in {"0", ""} and str(data.get("id", "")) == "31313131":
            return True
    return False

DEFAULT_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Origin": "https://etempmail.com",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

def _random_password(length: int = 20) -> str:
    """Random high-entropy password (letters, digits, two symbols) for a throwaway identity."""
    alphabet = string.ascii_letters + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(length - 2))
    return f"{body}!{secrets.choice('Aa1')}"


@dataclass(slots=True)
class Mailbox:
    """A live disposable inbox."""

    id: str
    provider: str
    address: str
    recovery_key: str | None = None
    cookies: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_handle(self) -> dict[str, Any]:
        return {
            "mailbox_id": self.id,
            "provider": self.provider,
            "address": self.address,
            "recovery_key": self.recovery_key,
            "cookies": self.cookies,
        }


@dataclass(slots=True)
class Message:
    id: str
    subject: str
    sender: str
    body: str

    def verification_target(self) -> str | None:
        """First plausible verification URL, else the first 6-digit code."""
        for pattern in _VERIFY_PATTERNS:
            match = re.search(pattern, self.body, re.IGNORECASE)
            if match:
                return match.group(0)
        return None


class TempMailClient:
    """HTTP client for a temp-mail provider, endpoints supplied by config."""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        token_provider: TokenProvider | None = None,
        timeout_s: float = 40.0,
    ) -> None:
        self.config = dict(config)
        self.base_url = str(self.config.get("base_url", "")).rstrip("/")
        self.endpoints: dict[str, str] = dict(self.config.get("endpoints") or {})
        self.headers = {**DEFAULT_HEADERS, **dict(self.config.get("headers") or {})}
        self.token_provider = token_provider
        self.timeout_s = timeout_s
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(follow_redirects=True))

    # -- plumbing ----------------------------------------------------------------
    def _url(self, name: str) -> str:
        path = self.endpoints.get(name)
        if not path:
            raise UnsupportedCapabilityError(
                f"mailbox provider has no {name!r} endpoint configured", endpoint=name
            )
        return path if str(path).startswith("http") else f"{self.base_url}{path}"

    async def _post(self, name: str, data: Mapping[str, Any], cookies: Mapping[str, str] | None = None) -> Any:
        headers = dict(self.headers)
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        async with self._client_factory() as client:
            try:
                resp = await client.post(self._url(name), data=dict(data), headers=headers, timeout=self.timeout_s)
            except httpx.HTTPError as exc:
                raise AespError(ErrorCode.E_PROVIDER_UNAVAILABLE, f"mailbox transport failure: {exc}") from exc
            if resp.status_code == 403:
                raise AespError(
                    ErrorCode.E_FORBIDDEN,
                    "mailbox provider refused the request (challenge not solved)",
                    details={"status": 403, "endpoint": name},
                )
            if resp.status_code >= 400:
                raise AespError(
                    ErrorCode.E_PROVIDER_UPSTREAM,
                    f"mailbox provider returned {resp.status_code}",
                    details={"endpoint": name, "body": resp.text[:300]},
                )
            try:
                return resp.json()
            except ValueError:
                return {"raw": resp.text}

    async def _token(self, action: str) -> str:
        if self.token_provider is None:
            raise AespError(
                ErrorCode.E_FORBIDDEN,
                "this mailbox provider is challenge-protected and no token provider is configured",
                details={
                    "action": action,
                    "remedy": "pass token_provider= (Playwright session, manual paste, or solver)",
                },
            )
        value = self.token_provider(action)
        if asyncio.iscoroutine(value):
            value = await value
        token = str(value or "").strip()
        if not token:
            raise AespError(ErrorCode.E_FORBIDDEN, f"no challenge token available for {action}")
        return token

    # -- operations --------------------------------------------------------------
    async def create(self) -> Mailbox:
        """Create a fresh address (POST getEmailAddress with a challenge token)."""
        token = await self._token("getEmailAddress")
        payload = await self._post("getEmailAddress", {"cf_token": token})
        data = payload.get("data") if isinstance(payload, Mapping) and "data" in payload else payload
        address = None
        if isinstance(data, Mapping):
            address = data.get("address") or data.get("email")
        if address and _looks_like_decoy(address, data):
            # The provider answers bot traffic with a fake mailbox that looks successful. Using it
            # would silently poison every downstream step, so it is a hard failure with the evidence.
            raise AespError(
                ErrorCode.E_FORBIDDEN,
                "mailbox provider returned a decoy address (it detected automation)",
                details={
                    "endpoint": "getEmailAddress",
                    "address": str(address)[:120],
                    "markers": [m for m in _DECOY_MARKERS if m in str(address).lower()],
                    "remedy": "use a challenge-free mailbox provider or a different egress",
                },
            )
        if not address:
            raise AespError(
                ErrorCode.E_PROVIDER_SCHEMA,
                "mailbox response did not include an address",
                details={"keys": sorted(map(str, payload))[:10] if isinstance(payload, Mapping) else None},
            )
        return Mailbox(
            id=new_id("mailbox"),
            provider=self.base_url,
            address=str(address),
            recovery_key=(data.get("recovery_key") or data.get("recoveryKey")) if isinstance(data, Mapping) else None,
            raw=dict(data) if isinstance(data, Mapping) else {},
        )

    async def inbox(self, mailbox: Mailbox) -> list[Message]:
        payload = await self._post("getInbox", {}, cookies=mailbox.cookies)
        rows = payload
        if isinstance(payload, Mapping):
            rows = payload.get("messages") or payload.get("data") or payload.get("inbox") or []
        messages: list[Message] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                messages.append(
                    Message(
                        id=str(row.get("id", len(messages))),
                        subject=str(row.get("subject", "")),
                        sender=str(row.get("from") or row.get("sender") or ""),
                        body=str(row.get("body") or row.get("message") or row.get("html") or ""),
                    )
                )
        return messages

    async def read(self, mailbox: Mailbox, message_id: str) -> str:
        headers = dict(self.headers)
        if mailbox.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in mailbox.cookies.items())
        async with self._client_factory() as client:
            resp = await client.get(
                self._url("email"), params={"id": message_id}, headers=headers, timeout=self.timeout_s
            )
            return resp.text

    async def extend(self, mailbox: Mailbox) -> None:
        await self._post("moreMinutes", {}, cookies=mailbox.cookies)

    async def destroy(self, mailbox: Mailbox) -> None:
        await self._post("deleteEmailAddress", {}, cookies=mailbox.cookies)

    async def wait_for_verification(
        self,
        mailbox: Mailbox,
        *,
        timeout_s: float = 180.0,
        poll_s: float = 3.0,
        attempts: int = 60,
    ) -> str:
        """Poll the inbox until a verification link/code appears."""
        deadline = asyncio.get_event_loop().time() + timeout_s
        loops = 0
        while asyncio.get_event_loop().time() < deadline and loops < attempts:
            loops += 1
            for message in await self.inbox(mailbox):
                body = message.body or await self.read(mailbox, message.id)
                target = Message(
                    id=message.id, subject=message.subject, sender=message.sender, body=body
                ).verification_target()
                if target:
                    return target
            await asyncio.sleep(poll_s)
        raise AespError(
            ErrorCode.E_PROVIDER_UPSTREAM,
            "no verification message arrived before the deadline",
            details={"mailbox": mailbox.address, "timeout_s": timeout_s},
            retryable=True,
        )


class TempMailProvisioner:
    """Create provider accounts backed by disposable mailboxes (implements ``Provisioner``)."""

    def __init__(
        self,
        mailbox_config: Mapping[str, Any],
        *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        token_provider: TokenProvider | None = None,
        password_factory: Callable[[], str] | None = None,
        vault: Any = None,
        provider_id: str = "stealth_web",
        words_remaining: int | None = None,
        tries_remaining: int | None = None,
    ) -> None:
        self.mail = TempMailClient(
            mailbox_config,
            client_factory=client_factory,
            token_provider=token_provider,
        )
        self.vault = vault
        self.provider_id = provider_id
        self.password_factory = password_factory or _random_password
        self.words_remaining = words_remaining
        self.tries_remaining = tries_remaining
        self.created: list[Mailbox] = []

    async def provision(self, provider_id: str) -> Mapping[str, Any]:
        mailbox = await self.mail.create()
        self.created.append(mailbox)
        password = self.password_factory()
        credential_id: str | None = None
        if self.vault is not None:
            credential_id = self.vault.put(
                provider_id,
                f"{mailbox.address}",
                {"email": mailbox.address, "password": password, "cookies": mailbox.cookies},
            )
        return {
            "account_id": new_id("account"),
            "email": mailbox.address,
            "password": password,
            "credential_id": credential_id,
            "mailbox_id": mailbox.id,
            "words_remaining": self.words_remaining,
            "tries_remaining": self.tries_remaining,
            "limits": {"plan": "trial", "source": "disposable-mailbox"},
        }
