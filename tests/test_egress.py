"""Egress pool + router: selection, parking, and the rotation contract seen by the adapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from aesp.core.db import Database
from aesp.core.errors import AespError, ErrorCode
from aesp.core.models import (
    ProviderCapabilities,
    ProviderRecord,
    RefineItem,
    RefineRequest,
)
from aesp.net import EgressEndpoint, EgressRouter, ProxyPool
from aesp.providers.accounts import AccountBank
from aesp.providers.base import AdapterContext
from aesp.providers.builtin.stealth_web import StealthWebProvider
from aesp.providers.wire_envelope import EnvelopeCodec

NOW = datetime(2026, 11, 27, 21, 30, tzinfo=UTC)


def _pool(**overrides: Any) -> ProxyPool:
    rows = overrides.pop(
        "rows",
        [
            {"id": "a", "host": "10.0.0.1", "port": 8080, "latency_ms": 300},
            {"id": "b", "host": "10.0.0.2", "port": 8080, "latency_ms": 120},
            {"id": "c", "host": "10.0.0.3", "port": 1080, "scheme": "socks5", "latency_ms": 900},
        ],
    )
    return ProxyPool(rows, **overrides)


# -- endpoint parsing ------------------------------------------------------------


def test_parse_plain_and_authenticated_specs() -> None:
    plain = EgressEndpoint.parse("1.2.3.4:8080", index=7)
    assert (plain.scheme, plain.host, plain.port) == ("http", "1.2.3.4", 8080)
    assert plain.id == "ep-0007"

    auth = EgressEndpoint.parse("socks5://user:p%40ss@proxy.test:1080")
    assert auth.scheme == "socks5" and auth.username == "user"
    assert "p%40ss" in auth.url
    assert "p%40ss" not in auth.redacted
    assert auth.redacted == "socks5://proxy.test:1080"


def test_parse_rejects_unusable_rows() -> None:
    for spec in ("1.2.3.4", "gopher://x:1", "http://:8080"):
        try:
            EgressEndpoint.parse(spec)
        except ValueError:
            continue
        raise AssertionError(f"{spec!r} should not parse")


# -- selection -------------------------------------------------------------------


def test_least_failures_prefers_healthy_then_fast() -> None:
    pool = _pool()
    first = pool.lease(NOW)
    assert first is not None and first.id == "b"

    pool.mark_failure(first, NOW, error="reset", park=False)
    second = pool.lease(NOW, exclude={first.id})
    assert second is not None and second.id == "a"


def test_disabled_endpoints_are_never_leased() -> None:
    pool = _pool()
    pool.get("b").disabled = True  # type: ignore[union-attr]
    assert [ep.id for ep in pool.available(NOW)] == ["a", "c"]


def test_plan_is_distinct_then_direct_fallback() -> None:
    pool = _pool(max_attempts=2)
    router = EgressRouter(pool, clock=lambda: NOW)
    plan = router.attempts(provider_id="humanizerWeb.test")
    ids = [ep.id if ep else None for ep in plan]
    assert ids == ["b", "a", None]


def test_plan_drops_direct_when_fallback_disabled() -> None:
    pool = _pool(max_attempts=5, direct_fallback=False)
    router = EgressRouter(pool, clock=lambda: NOW)
    assert None not in router.attempts()


# -- parking ---------------------------------------------------------------------


def test_ip_limit_parks_until_next_utc_midnight() -> None:
    pool = _pool()
    target = pool.get("a")
    assert target is not None
    pool.mark_ip_limit(target, NOW)
    assert target.parked_reason == "ip_limit"
    assert target.cooldown_until == "2026-11-28T00:00:00.000Z"
    assert pool.is_available(target, NOW) is False
    assert pool.is_available(target, NOW + timedelta(hours=3)) is True


def test_retry_after_rule_uses_header_seconds() -> None:
    pool = _pool(ip_limit_cooldown="retry_after")
    target = pool.get("b")
    assert target is not None
    pool.mark_ip_limit(target, NOW, retry_after_s=120)
    assert pool.is_available(target, NOW + timedelta(seconds=60)) is False
    assert pool.is_available(target, NOW + timedelta(seconds=121)) is True


def test_transport_failures_park_after_threshold() -> None:
    pool = _pool(failure_threshold=2, failure_cooldown_s=30)
    target = pool.get("c")
    assert target is not None
    pool.mark_failure(target, NOW, error="timeout")
    assert target.cooldown_until is None
    pool.mark_failure(target, NOW, error="timeout")
    assert target.parked_reason == "failure"
    assert pool.available(NOW + timedelta(seconds=31))


def test_stats_reports_parked_and_available() -> None:
    pool = _pool()
    pool.mark_ip_limit(pool.get("a"), NOW)  # type: ignore[arg-type]
    stats = pool.stats(NOW)
    assert stats["total"] == 3 and stats["available"] == 2 and stats["parked"] == 1
    assert {row["id"] for row in stats["endpoints"]} == {"a", "b", "c"}


# -- config + persistence --------------------------------------------------------


def test_from_config_merges_file_and_inline(tmp_path: Path) -> None:
    proxies = tmp_path / ".recon" / "proxies.json"
    proxies.parent.mkdir(parents=True)
    proxies.write_text(
        json.dumps({"endpoints": [{"id": "file-1", "host": "9.9.9.9", "port": 3128}]}),
        encoding="utf-8",
    )
    cfg = {
        "enabled": True,
        "strategy": "fastest",
        "pool": {"file": ".recon/proxies.json", "inline": ["127.0.0.1:25344"]},
    }
    pool = ProxyPool.from_config(cfg, root=tmp_path)
    assert {ep.id for ep in pool.endpoints} == {"file-1", "inline-0000"}
    assert pool.strategy == "fastest"


def test_router_from_config_is_none_when_disabled() -> None:
    assert EgressRouter.from_config({"enabled": False}) is None
    assert EgressRouter.from_config(None) is None


def test_save_roundtrip_keeps_cooldowns(tmp_path: Path) -> None:
    pool = _pool()
    pool.mark_ip_limit(pool.get("a"), NOW)  # type: ignore[arg-type]
    path = pool.save(tmp_path / "proxies.json")
    reloaded = ProxyPool.from_config({"pool": {"file": str(path)}})
    assert reloaded.get("a").cooldown_until == "2026-11-28T00:00:00.000Z"  # type: ignore[union-attr]


# -- router classification -------------------------------------------------------


def _limit_error(body: dict[str, Any] | None = None) -> AespError:
    details = {"ip_limit": True, "code": "IP_LIMIT"}
    details.update(body or {})
    return AespError(ErrorCode.E_RATE_LIMITED, "limit", details=details)


def test_classify_separates_ip_cap_from_account_cap() -> None:
    assert EgressRouter.classify(_limit_error()) == "ip_limit"
    account_cap = AespError(ErrorCode.E_RATE_LIMITED, "daily", details={"ip_limit": False})
    assert EgressRouter.classify(account_cap) == "retryable"
    assert EgressRouter.classify(AespError(ErrorCode.E_AUTH, "nope")) == "fatal"
    assert EgressRouter.classify(AespError(ErrorCode.E_PROVIDER_SCHEMA, "drift")) == "fatal"


def test_report_parks_endpoint_on_ip_cap() -> None:
    pool = _pool()
    router = EgressRouter(pool, clock=lambda: NOW)
    target = pool.get("b")
    assert target is not None
    assert router.report(target, exc=_limit_error({"retry_after": "30"})) == "parked"
    assert target.parked_reason == "ip_limit"


def test_trace_never_leaks_credentials() -> None:
    ep = EgressEndpoint.parse("http://user:secret@1.2.3.4:8080")
    row = EgressRouter.trace(ep, attempt=1, outcome="ok")
    assert "secret" not in json.dumps(row)
    assert row["endpoint"] == "http://1.2.3.4:8080"


# -- adapter integration ---------------------------------------------------------


def _record() -> ProviderRecord:
    return ProviderRecord(
        id="humanizerWeb.test",
        kind="stealth_web",
        enabled=True,
        config={
            "base_url": "https://humanizer.test",
            "mode": "per_item",
            "endpoints": {"humanize": "/api/humanize", "usage": "/api/usage"},
            "envelope": {"enabled": True, "key_prefix": "test-key"},
        },
        capabilities=ProviderCapabilities(max_words_per_request=1000, max_items_per_request=1),
    )


def _context(tmp_path: Path, *, egress: Any = None) -> AdapterContext:
    db = Database.open(tmp_path / "egress.db")
    _ = AccountBank(db)
    db.execute(
        "INSERT INTO accounts(id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        ("acc_t", "humanizerWeb.test", "t", "crd_t", "trial", 1, "{}", "2026-01-01T00:00:00.000Z", ""),
    )
    db.execute(
        "INSERT INTO account_state(account_id, provider_id, status, email, words_remaining, tries_remaining)"
        " VALUES (?,?,?,?,?,?)",
        ("acc_t", "humanizerWeb.test", "new", "t@example.test", 5000, 10),
    )
    return AdapterContext(
        credential_resolver=lambda cid: {"cookies": {"session": "abc"}, "tries_remaining": 9},
        http_client_factory=httpx.AsyncClient,
        db=db,
        egress=egress,
    )


def _request() -> RefineRequest:
    return RefineRequest(
        batch_id="bat_t",
        provider_id="humanizerWeb.test",
        account_id="acc_t",
        items=[RefineItem(id="it_1", text="Sentence one is here. Sentence two follows.")],
    )


def _ok_body() -> dict[str, Any]:
    codec = EnvelopeCodec(key_prefix="test-key")
    return codec.encode(
        {
            "sentences": [{"id": 0, "sentence": "Sentence one is here.", "score": 0.1}],
            "usage": {"planName": "Free", "maxWords": 1000, "humanize": {"used": 1, "limit": 10}},
        }
    )


async def test_adapter_rotates_to_next_endpoint_on_ip_limit(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if len(seen) == 1:
            return httpx.Response(
                429,
                json={
                    "error": "Daily limit reached.",
                    "code": "IP_LIMIT",
                    "used": 20,
                    "limit": 20,
                },
            )
        return httpx.Response(200, json=_ok_body())

    pool = _pool(rows=["http://10.0.0.1:8080", "http://10.0.0.2:8080"], max_attempts=2, direct_fallback=False)
    router = EgressRouter(pool, clock=lambda: NOW, transport=lambda _ep: httpx.MockTransport(handler))
    provider = StealthWebProvider(_record(), _context(tmp_path, egress=router))

    response = await provider.refine(_request())

    item = response.items[0]
    assert item.refined_text
    trail = item.metadata["egress"]["attempts"]
    assert [row["outcome"] for row in trail] == ["parked", "ok"]
    assert trail[0]["ip_limit"] is True
    assert trail[0]["endpoint_id"] != trail[1]["endpoint_id"]
    assert pool.get(trail[0]["endpoint_id"]).parked_reason == "ip_limit"  # type: ignore[union-attr]


async def test_adapter_does_not_rotate_on_fatal_errors(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"message": "session rejected"})

    pool = _pool(rows=["http://10.0.0.1:8080", "http://10.0.0.2:8080"], max_attempts=2)
    router = EgressRouter(pool, clock=lambda: NOW, transport=lambda _ep: httpx.MockTransport(handler))
    provider = StealthWebProvider(_record(), _context(tmp_path, egress=router))

    try:
        await provider.refine(_request())
    except AespError as exc:
        assert exc.code is ErrorCode.E_AUTH
    else:  # pragma: no cover - the call must fail
        raise AssertionError("401 must not be swallowed")
    assert calls["n"] == 1


async def test_adapter_without_router_uses_plain_client(tmp_path: Path) -> None:
    ctx = _context(tmp_path)
    ctx.http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_ok_body()))
    )
    provider = StealthWebProvider(_record(), ctx)
    response = await provider.refine(_request())
    assert "egress" not in response.items[0].metadata
