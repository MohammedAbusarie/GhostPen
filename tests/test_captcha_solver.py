"""CAPTCHA capability tests: solver client contract, error mapping, config resolution."""

from __future__ import annotations

import httpx
import pytest

from aesp.core.errors import AespError, ErrorCode
from aesp.providers.captcha import (
    HttpTokenSolver,
    ManualTokenProvider,
    NullTokenProvider,
    SolverConfig,
    solver_from_config,
    token_provider_from_config,
)


def _solver(handler) -> HttpTokenSolver:
    return HttpTokenSolver(
        SolverConfig(base_url="http://solver.test", timeout_s=5),
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def test_solve_returns_the_token() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.read().decode()
        return httpx.Response(200, json={"token": "1." + "a" * 40, "elapsed": "2.2s", "status": "completed"})

    token = await _solver(handler).solve("https://target.test/sign-up", "0x4AAA")
    assert token.startswith("1.")
    assert '"sitekey": "0x4AAA"' in seen["body"] or '"sitekey":"0x4AAA"' in seen["body"]


async def test_solver_timeout_maps_to_forbidden_with_the_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"success": False, "message": "websocket read timed out"})

    with pytest.raises(AespError) as exc:
        await _solver(handler).solve("https://target.test", "0x4AAA")
    assert exc.value.code is ErrorCode.E_FORBIDDEN
    assert "egress" in exc.value.message
    assert "proxy" in exc.value.details["hint"]


async def test_solver_capacity_maps_to_rate_limited() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"success": False, "message": "busy"})

    with pytest.raises(AespError) as exc:
        await _solver(handler).solve("https://target.test", "0x4AAA")
    assert exc.value.code is ErrorCode.E_RATE_LIMITED
    assert exc.value.retryable is True


async def test_solver_garbage_maps_to_schema_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    with pytest.raises(AespError) as exc:
        await _solver(handler).solve("https://target.test", "0x4AAA")
    assert exc.value.code is ErrorCode.E_PROVIDER_SCHEMA


async def test_health_reports_capacity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "capacity": 2, "available": 2})
        return httpx.Response(404)

    health = await _solver(handler).health()
    assert health["capacity"] == 2


async def test_proxy_is_forwarded_when_configured() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.read().decode()
        return httpx.Response(200, json={"token": "1." + "b" * 40})

    solver = HttpTokenSolver(
        SolverConfig(base_url="http://solver.test", proxy="socks5://u:p@10.0.0.1:1080"),
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await solver.solve("https://target.test", "0x4AAA")
    assert "socks5://u:p@10.0.0.1:1080" in captured["body"]


async def test_null_provider_refuses_with_remedy() -> None:
    with pytest.raises(AespError) as exc:
        await NullTokenProvider()("signup")
    assert exc.value.code is ErrorCode.E_FORBIDDEN
    assert "solver_url" in exc.value.details["remedy"]


async def test_manual_provider_returns_what_the_human_gives() -> None:
    provider = ManualTokenProvider(lambda action: "human-token")
    assert await provider("signup") == "human-token"


def test_config_resolution_prefers_explicit_solver() -> None:
    assert solver_from_config({}) is None
    assert solver_from_config({"base_url": "http://127.0.0.1:407"}).config.base_url.endswith("407")
    provider = token_provider_from_config(
        {"solver": {"base_url": "http://127.0.0.1:407"}, "sitekey": "0x4AAA", "token_url": "https://t.test"}
    )
    assert callable(provider)
    assert token_provider_from_config(None).__class__ is NullTokenProvider
