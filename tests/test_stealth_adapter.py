"""Session-provider adapter contract tests, driven by the real captured payloads.

Fixtures in ``fixtures/stealth_*`` were frozen from a live browser capture (see
docs/REVERSE-ENGINEERING.md), so these tests fail the day the vendor changes the envelope or the
response shape — which is exactly the signal the pipeline needs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.models import (
    Account,
    ProviderCapabilities,
    ProviderRecord,
    RefineItem,
    RefineRequest,
    SegmentStatus,
)
from aesp.providers.accounts import AccountBank
from aesp.providers.base import AdapterContext
from aesp.providers.builtin.stealth_web import StealthWebProvider
from aesp.providers.wire_envelope import EnvelopeCodec

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "fixtures"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# -- envelope ------------------------------------------------------------------------------


def test_real_capture_decodes_with_the_recovered_contract() -> None:
    codec = EnvelopeCodec()
    captured = _fixture("stealth_demo_response.json")
    assert set(captured) == {"d", "s"}
    decoded = codec.decode(captured)
    assert "sentences" in decoded
    assert decoded["requestStatus"] == "succeeded"
    scores = [row["score"] for row in decoded["sentences"]]
    assert scores and all(isinstance(s, float) for s in scores)
    usage = decoded["demoUsage"]
    assert usage["ip"]["limit"] >= 1 and usage["device"]["limit"] >= 1


def test_roundtrip_and_drift_detection() -> None:
    codec = EnvelopeCodec()
    payload = {"text": "hello", "requestId": "abc", "nested": {"a": [1, 2, 3]}}
    encoded = codec.encode(payload)
    assert codec.decode(encoded) == payload
    assert codec.detect(encoded)["schema"] == "envelope"
    assert codec.detect({"sentences": []})["schema"] == "plain_json"
    assert codec.detect({"nope": 1})["ok"] is False
    # A rotated key must be reported, never silently mis-parsed.
    other = EnvelopeCodec(key_prefix="different-key")
    drifted = other.encode(payload)
    assert codec.detect(drifted)["ok"] is False


def test_nonce_shape_matches_the_client() -> None:
    nonce = EnvelopeCodec().new_nonce()
    assert 8 <= len(nonce) <= 16
    assert nonce.isalnum()


# -- adapter -------------------------------------------------------------------------------


def _record(**overrides: Any) -> ProviderRecord:
    config = {
        "base_url": "https://humanizer.test",
        "mode": "per_item",
        "endpoints": {"humanize": "/api/humanize", "usage": "/api/usage"},
        "envelope": {"enabled": True, "key_prefix": "test-key"},
        "response": {
            "sentences_path": "sentences",
            "sentence_text_field": "sentence",
            "sentence_score_field": "score",
            "text_path": "humanized",
        },
        "thresholds": {"pass_below": 0.35, "flag_above": 0.6},
        "headers": {"Referer": "https://humanizer.test/humanizer"},
    }
    config.update(overrides.pop("config", {}))
    return ProviderRecord(
        id="humanizerWeb.test",
        kind="stealth_web",
        enabled=True,
        config=config,
        capabilities=ProviderCapabilities(max_words_per_request=1000, max_items_per_request=1),
    )


def _deps(tmp_path: Path) -> tuple[Database, AccountBank, AdapterContext]:
    db = Database.open(tmp_path / "adapter.db")
    bank = AccountBank(db)
    account = bank.provision if hasattr(bank, "provision") else None  # not used here
    _ = account
    db.execute(
        "INSERT INTO accounts(id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        ("acc_test", "humanizerWeb.test", "t1", "crd_test", "trial", 1, "{}", "2026-01-01T00:00:00.000Z", ""),
    )
    db.execute(
        "INSERT INTO account_state(account_id, provider_id, status, email, words_remaining, tries_remaining)"
        " VALUES (?,?,?,?,?,?)",
        ("acc_test", "humanizerWeb.test", "new", "t1@example.test", 1000, 10),
    )
    ctx = AdapterContext(
        credential_resolver=lambda cid: {"cookies": {"session": "abc"}, "words_remaining": 400, "tries_remaining": 9},
        http_client_factory=httpx.AsyncClient,
        clock=None or __import__("aesp.core.context", fromlist=["SystemClock"]).SystemClock(),
        db=db,
    )
    return db, bank, ctx


def _responder(decoded: dict[str, Any], status: int = 200) -> httpx.MockTransport:
    codec = EnvelopeCodec(key_prefix="test-key")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=codec.encode(decoded))

    return httpx.MockTransport(handler)


async def test_refine_maps_scores_to_segment_status(tmp_path: Path) -> None:
    db, _, ctx = _deps(tmp_path)
    ctx.http_client_factory = lambda: httpx.AsyncClient(transport=_responder({
        "sentences": [
            {"id": 0, "sentence": "The first sentence reads naturally.", "score": 0.05},
            {"id": 1, "sentence": "Furthermore, it is crucial to note the paradigm.", "score": 0.92},
            {"id": 2, "sentence": "The third one is borderline.", "score": 0.5},
        ],
        "humanized": "unused",
    }))
    provider = StealthWebProvider(_record(), ctx)
    request = RefineRequest(
        batch_id="bat_test",
        provider_id="humanizerWeb.test",
        account_id="acc_test",
        items=[RefineItem(id="itm_1", text="Furthermore, it is crucial to note the paradigm.")],
    )
    response = await provider.refine(request)
    item = response.items[0]
    statuses = [s.status for s in item.segments]
    assert statuses == [SegmentStatus.PASSED, SegmentStatus.FLAGGED, SegmentStatus.PENDING]
    assert item.refined_text.startswith("The first sentence")
    assert response.usage.words_in >= 1
    # The bank learned the account has less allowance than before.
    bank = AccountBank(db)
    assert bank.get("acc_test").words_remaining == 400


async def test_auth_failure_is_not_retryable_and_maps_to_e_auth(tmp_path: Path) -> None:
    db, _, ctx = _deps(tmp_path)
    ctx.http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(403, json={"error": "Forbidden"}))
    )
    provider = StealthWebProvider(_record(), ctx)
    request = RefineRequest(
        batch_id="bat_test",
        provider_id="humanizerWeb.test",
        account_id="acc_test",
        items=[RefineItem(id="itm_1", text="text")],
    )
    with pytest.raises(Exception) as exc:
        await provider.refine(request)
    assert getattr(exc.value, "code", None) == "E_AUTH"


async def test_rate_limit_maps_to_e_rate_limited(tmp_path: Path) -> None:
    db, _, ctx = _deps(tmp_path)
    ctx.http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, headers={"retry-after": "60"}))
    )
    provider = StealthWebProvider(_record(), ctx)
    request = RefineRequest(
        batch_id="bat_test", provider_id="humanizerWeb.test", account_id="acc_test",
        items=[RefineItem(id="itm_1", text="text")],
    )
    with pytest.raises(Exception) as exc:
        await provider.refine(request)
    assert getattr(exc.value, "code", None) == "E_RATE_LIMITED"


async def test_schema_drift_is_reported_not_crashed(tmp_path: Path) -> None:
    db, _, ctx = _deps(tmp_path)
    # Envelope intact, but the vendor renamed "sentences".
    ctx.http_client_factory = lambda: httpx.AsyncClient(
        transport=_responder({"batches": [{"text": "x", "flag": True}]})
    )
    provider = StealthWebProvider(_record(), ctx)
    request = RefineRequest(
        batch_id="bat_test", provider_id="humanizerWeb.test", account_id="acc_test",
        items=[RefineItem(id="itm_1", text="text")],
    )
    with pytest.raises(Exception) as exc:
        await provider.refine(request)
    err = exc.value
    assert getattr(err, "code", None) == "E_PROVIDER_SCHEMA"
    assert err.details["drift"]["ok"] is True  # envelope fine, payload shape changed
    assert "keys" in err.details


async def test_usage_probe_decodes_envelope(tmp_path: Path) -> None:
    db, _, ctx = _deps(tmp_path)
    ctx.http_client_factory = lambda: httpx.AsyncClient(
        transport=_responder({"plan": "free", "remaining": {"humanizations": 7, "words": 812}})
    )
    provider = StealthWebProvider(_record(), ctx)
    usage = await provider.fetch_usage({"cookies": {"session": "abc"}})
    assert usage["remaining"]["humanizations"] == 7


def test_config_validation_flags_missing_endpoints() -> None:
    provider = StealthWebProvider(_record(config={"endpoints": {"humanize": "/api/humanize"}}), None)
    issues = provider.validate_config(provider.config)
    assert any(i.field == "endpoints.usage" for i in issues)
    assert not any(i.field == "base_url" for i in issues)


def test_capabilities_collapse_to_one_item_per_call() -> None:
    provider = StealthWebProvider(_record(), None)
    assert provider.capabilities().max_items_per_request == 1


def test_context_dataclass_is_stable() -> None:
    # Guard against accidental adapter-context drift used by the bank.
    ctx = Context(db=Database.open(":memory:"), config=None)  # type: ignore[arg-type]
    assert ctx.clock is not None
    _ = Account
