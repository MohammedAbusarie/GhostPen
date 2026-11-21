"""Offline contract tests for HttpJsonProvider and OpenAICompatibleProvider using httpx.MockTransport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from aesp.core.errors import AespError, ErrorCode
from aesp.core.models import (
    Pricing,
    ProviderCapabilities,
    ProviderRecord,
    RefineItem,
    RefineRequest,
)
from aesp.providers import (
    AdapterContext,
    HttpJsonProvider,
    OpenAICompatibleProvider,
    redact_headers,
    resolve_json_path,
)


def _official_record() -> ProviderRecord:
    return ProviderRecord(
        id="official.default",
        kind="http_json",
        version="0.1.0",
        enabled=True,
        priority=10,
        config={
            "endpoint": "https://provider.example.invalid/v1/refine",
            "method": "POST",
            "headers": {
                "X-Custom-Trace": "trace-001",
                "X-Secret-Token": "secondary-secret-value",
            },
            "auth": {
                "type": "bearer",
                "credential_id": "crd_test1",
                "header_name": "Authorization",
                "prefix": "Bearer ",
            },
            "request": {
                "template": {
                    "model": "editorial-v1",
                    "temperature": 0.4,
                    "max_tokens": 2048,
                    "messages": [
                        {"role": "system", "content": "{{instructions}}"},
                        {"role": "user", "content": "{{wire_payload}}"},
                    ],
                },
                "json_paths": {
                    "text": "choices[0].message.content",
                    "usage_prompt": "usage.prompt_tokens",
                    "usage_completion": "usage.completion_tokens",
                    "finish_reason": "choices[0].finish_reason",
                },
            },
            "response": {
                "error_paths": ["error.code", "error.message"],
                "success_status": [200],
            },
        },
        capabilities=ProviderCapabilities(
            max_words_per_request=2500,
            max_tokens_per_request=4096,
            max_items_per_request=25,
            pricing=Pricing(unit="words", per_unit=0.001, currency="USD"),
        ),
    )


def _sample_request(provider_id: str = "official.default") -> RefineRequest:
    return RefineRequest(
        batch_id="bat_01HTTP",
        provider_id=provider_id,
        account_id="acc_01HTTP",
        task="refine",
        instructions="Polish academic prose.",
        items=[
            RefineItem(id="itm_1", text="First sentence to refine."),
            RefineItem(id="itm_2", text="Second sentence to refine."),
        ],
    )


def test_resolve_json_path_dotted_and_brackets() -> None:
    """resolve_json_path traverses dotted keys and bracket array indices."""
    payload = {
        "choices": [
            {"message": {"content": "hello world"}, "finish_reason": "stop"},
        ],
        "usage": {"prompt_tokens": 42, "completion_tokens": 17},
    }
    assert resolve_json_path(payload, "choices[0].message.content") == "hello world"
    assert resolve_json_path(payload, "usage.prompt_tokens") == 42
    assert resolve_json_path(payload, "choices[5].message", default=None) is None

    with pytest.raises(AespError) as exc_info:
        resolve_json_path(payload, "choices[0].message.nonexistent")
    assert exc_info.value.code is ErrorCode.E_PROVIDER_SCHEMA


@pytest.mark.asyncio
async def test_http_json_happy_path_and_secret_redaction() -> None:
    """HttpJsonProvider renders request template, extracts via json_paths, and redacts secret headers."""
    captured_requests: list[httpx.Request] = []
    secret_bearer = "sk_super_confidential_value_12345"

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        wire_reply = (
            '<AESP_BATCH id="bat_01HTTP" items="2">\n'
            '<AESP_ITEM id="itm_1">Refined first sentence.</AESP_ITEM>\n'
            '<AESP_ITEM id="itm_2">Refined second sentence.</AESP_ITEM>\n'
            "</AESP_BATCH>"
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": wire_reply},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80},
            },
        )

    transport = httpx.MockTransport(handler)
    ctx = AdapterContext(
        credential_resolver=lambda cid: {"api_key": secret_bearer} if cid == "crd_test1" else {},
        http_client_factory=lambda: httpx.AsyncClient(transport=transport),
    )
    provider = HttpJsonProvider(_official_record(), ctx)
    resp = await provider.refine(_sample_request())

    assert len(captured_requests) == 1
    sent = captured_requests[0]
    assert sent.headers["Authorization"] == f"Bearer {secret_bearer}"
    sent_json = json.loads(sent.content.decode("utf-8"))
    assert sent_json["model"] == "editorial-v1"
    assert sent_json["messages"][0]["content"] == "Polish academic prose."
    assert '<AESP_ITEM id="itm_1">First sentence to refine.</AESP_ITEM>' in sent_json["messages"][1]["content"]

    # Verify extracted items & usage
    assert len(resp.items) == 2
    assert resp.items[0].id == "itm_1"
    assert resp.items[0].refined_text == "Refined first sentence."
    assert resp.items[1].id == "itm_2"
    assert resp.items[1].refined_text == "Refined second sentence."
    assert resp.integrity.ok
    assert resp.usage.tokens_in == 120
    assert resp.usage.tokens_out == 80
    assert resp.usage.words_in == 8

    # Verify audit request has redacted headers matching key/token/secret/password/authorization
    audit = provider.last_audit_request
    assert audit is not None
    assert audit["headers"]["Authorization"] == "***"
    assert audit["headers"]["X-Secret-Token"] == "***"
    assert audit["headers"]["X-Custom-Trace"] == "trace-001"
    assert secret_bearer not in json.dumps(audit)

    # Also test direct redact_headers helper
    redacted = redact_headers(
        {
            "Authorization": "Bearer secret",
            "X-Api-Key": "k1",
            "User-Password": "p1",
            "X-Client-Secret": "s1",
            "Auth-Token": "t1",
            "Accept": "application/json",
        }
    )
    assert redacted == {
        "Authorization": "***",
        "X-Api-Key": "***",
        "User-Password": "***",
        "X-Client-Secret": "***",
        "Auth-Token": "***",
        "Accept": "application/json",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "body", "expected_code", "expected_retryable"),
    [
        (429, {"error": {"code": "rate_limit", "message": "slow down"}}, ErrorCode.E_RATE_LIMITED, True),
        (401, {"error": {"code": "invalid_key", "message": "bad key"}}, ErrorCode.E_AUTH, False),
        (403, {"error": {"code": "forbidden", "message": "no access"}}, ErrorCode.E_FORBIDDEN, False),
        (500, {"error": {"code": "server_err", "message": "crash"}}, ErrorCode.E_PROVIDER_UNAVAILABLE, True),
        (503, {"error": {"code": "overloaded", "message": "busy"}}, ErrorCode.E_PROVIDER_UNAVAILABLE, True),
        (400, {"error": {"code": "bad_req", "message": "bad input"}}, ErrorCode.E_PROVIDER_UPSTREAM, False),
    ],
)
async def test_http_json_error_status_mapping(
    status_code: int,
    body: dict[str, Any],
    expected_code: ErrorCode,
    expected_retryable: bool,
) -> None:
    """HTTP 429->E_RATE_LIMITED, 401->E_AUTH, 403->E_FORBIDDEN, 5xx->E_PROVIDER_UNAVAILABLE, else->E_PROVIDER_UPSTREAM."""
    transport = httpx.MockTransport(
        lambda req: httpx.Response(status_code, json=body, headers={"Retry-After": "15"})
    )
    ctx = AdapterContext(
        credential_resolver=lambda _: {"api_key": "k"},
        http_client_factory=lambda: httpx.AsyncClient(transport=transport),
    )
    provider = HttpJsonProvider(_official_record(), ctx)

    with pytest.raises(AespError) as exc_info:
        await provider.refine(_sample_request())

    err = exc_info.value
    assert err.code is expected_code
    assert err.retryable is expected_retryable
    assert err.details["status_code"] == status_code
    assert err.details["upstream_error"]["error.code"] == body["error"]["code"]


@pytest.mark.asyncio
async def test_http_json_schema_mismatch_raises_e_provider_schema() -> None:
    """Missing json_paths or non-JSON payload maps to E_PROVIDER_SCHEMA."""
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"unexpected_shape": True})
    )
    ctx = AdapterContext(
        http_client_factory=lambda: httpx.AsyncClient(transport=transport),
    )
    provider = HttpJsonProvider(_official_record(), ctx)

    with pytest.raises(AespError) as exc_info:
        await provider.refine(_sample_request())
    assert exc_info.value.code is ErrorCode.E_PROVIDER_SCHEMA


@pytest.mark.asyncio
async def test_openai_compatible_provider_offline_mock_transport() -> None:
    """OpenAICompatibleProvider derives endpoint, template, and env key defaults from base_url + model + api_key_env."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '<AESP_ITEM id="itm_1">Local refined one.</AESP_ITEM>\n'
                                '<AESP_ITEM id="itm_2">Local refined two.</AESP_ITEM>'
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30},
            },
        )

    rec = ProviderRecord(
        id="local.openai_compatible",
        kind="openai_compatible",
        version="0.1.0",
        enabled=True,
        priority=50,
        config={
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "local-instruct-7b",
            "api_key_env": "AESP_LOCAL_KEY",
            "timeout_s": 30,
        },
    )
    transport = httpx.MockTransport(handler)
    ctx = AdapterContext(
        http_client_factory=lambda: httpx.AsyncClient(transport=transport),
        env={"AESP_LOCAL_KEY": "local_env_secret_key"},
    )
    provider = OpenAICompatibleProvider(rec, ctx)
    resp = await provider.refine(_sample_request("local.openai_compatible"))

    assert len(captured) == 1
    assert str(captured[0].url) == "http://127.0.0.1:11434/v1/chat/completions"
    assert captured[0].headers["Authorization"] == "Bearer local_env_secret_key"
    assert provider.last_audit_request is not None
    assert provider.last_audit_request["headers"]["Authorization"] == "***"
    assert [i.refined_text for i in resp.items] == ["Local refined one.", "Local refined two."]
