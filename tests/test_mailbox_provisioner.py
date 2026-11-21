"""Disposable-mailbox provisioner: endpoint contract, challenge gate, verification extraction."""

from __future__ import annotations

import httpx
import pytest

from aesp.core.errors import AespError, ErrorCode
from aesp.providers.mailbox import Message, TempMailClient, TempMailProvisioner

CONFIG = {
    "base_url": "https://mail.test",
    "endpoints": {
        "getEmailAddress": "/getEmailAddress",
        "getInbox": "/getInbox",
        "email": "/email",
        "moreMinutes": "/moreMinutes",
        "deleteEmailAddress": "/deleteEmailAddress",
    },
}


def _transport(routes: dict[str, object]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        payload = routes.get(path)
        if payload is None:
            return httpx.Response(404, json={"error": "not found"})
        if callable(payload):
            return payload(request)
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


async def test_create_requires_a_challenge_token() -> None:
    client = TempMailClient(CONFIG, client_factory=lambda: httpx.AsyncClient(transport=_transport({})))
    with pytest.raises(AespError) as exc:
        await client.create()
    assert exc.value.code is ErrorCode.E_FORBIDDEN
    assert exc.value.details["action"] == "getEmailAddress"


async def test_create_sends_the_token_and_returns_the_address() -> None:
    seen: dict[str, str] = {}

    def create(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, json={"address": "abc123@mail.test", "recovery_key": "rk-1"})

    client = TempMailClient(
        CONFIG,
        client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getEmailAddress": create})),
        token_provider=lambda action: "turnstile-token",
    )
    mailbox = await client.create()
    assert mailbox.address == "abc123@mail.test"
    assert mailbox.recovery_key == "rk-1"
    assert "cf_token=turnstile-token" in seen["body"]


async def test_inbox_normalises_message_rows() -> None:
    payload = {
        "messages": [
            {"id": 3, "subject": "Verify your email", "from": "no-reply@humanizer.test", "body": "Click https://humanizer.test/verify?token=abc123 to confirm"},
            {"id": 4, "subject": "Welcome", "from": "hi@humanizer.test"},
        ]
    }
    client = TempMailClient(
        CONFIG, client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getInbox": payload}))
    )
    mailbox = await TempMailClient(CONFIG, client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getEmailAddress": {"address": "x@mail.test"}})), token_provider=lambda a: "t").create()
    messages = await client.inbox(mailbox)
    assert [m.id for m in messages] == ["3", "4"]
    assert "verify" in messages[0].body


async def test_verification_target_extraction_prefers_links_then_codes() -> None:
    link = Message(id="1", subject="s", sender="f", body="Confirm: https://x.test/verify?token=zzz")
    assert link.verification_target() == "https://x.test/verify?token=zzz"
    code = Message(id="2", subject="s", sender="f", body="Your code is 748291, expires soon")
    assert code.verification_target() == "748291"
    empty = Message(id="3", subject="s", sender="f", body="no actionable content")
    assert empty.verification_target() is None


async def test_wait_for_verification_returns_the_link() -> None:
    mailbox_payload = {"messages": [{"id": 1, "subject": "Verify", "body": "https://humanizer.test/verify?token=abc"}]}
    client = TempMailClient(
        CONFIG,
        client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getInbox": mailbox_payload})),
    )
    mailbox = (await TempMailClient(
        CONFIG,
        client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getEmailAddress": {"address": "y@mail.test"}})),
        token_provider=lambda a: "t",
    ).create())
    target = await client.wait_for_verification(mailbox, timeout_s=2, poll_s=0.01, attempts=2)
    assert target.startswith("https://humanizer.test/verify")


async def test_provisioner_stores_credentials_in_the_vault() -> None:
    stored: dict[str, dict] = {}

    class Vault:
        def put(self, provider_id: str, label: str, secret: dict) -> str:  # noqa: ANN001
            stored[label] = secret
            return "crd_new"

    client = TempMailClient(
        CONFIG,
        client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getEmailAddress": {"address": "z@mail.test"}})),
        token_provider=lambda a: "t",
    )
    provisioner = TempMailProvisioner(
        CONFIG,
        client_factory=client._client_factory,
        token_provider=lambda a: "t",
        vault=Vault(),
        words_remaining=1000,
        tries_remaining=10,
    )
    payload = await provisioner.provision("humanizerWeb.test")
    assert payload["email"] == "z@mail.test"
    assert payload["credential_id"] == "crd_new"
    assert stored["z@mail.test"]["email"] == "z@mail.test"
    assert payload["tries_remaining"] == 10


async def test_challenge_refusal_maps_to_forbidden() -> None:
    client = TempMailClient(
        CONFIG,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))),
        token_provider=lambda a: "t",
    )
    with pytest.raises(AespError) as exc:
        await client.create()
    assert exc.value.code is ErrorCode.E_FORBIDDEN


async def test_decoy_mailbox_is_a_hard_failure_not_a_silent_success() -> None:
    """A challenge-protected provider answers bot traffic with a fake mailbox; never consume it."""
    decoy = {
        "id": "31313131",
        "address": "never.gonna.give.you.up.bot.brother@get-a-real-job.com.ip_logged",
        "creation_time": "0",
        "recover_key": "URNEXT_JOB_IS_WAITING_FOR_YOU",
    }
    client = TempMailClient(
        CONFIG,
        client_factory=lambda: httpx.AsyncClient(transport=_transport({"/getEmailAddress": decoy})),
        token_provider=lambda action: "token",
    )
    with pytest.raises(AespError) as exc:
        await client.create()
    assert exc.value.code is ErrorCode.E_FORBIDDEN
    assert "decoy" in exc.value.message
    assert exc.value.details["endpoint"] == "getEmailAddress"
