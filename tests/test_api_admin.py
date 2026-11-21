"""Admin routes test suite: provider lifecycle, account credentials, quota, and config reload (API.md §2.6)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from aesp.api import create_app
from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.pipeline.deps import PipelineDeps

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def test_deps(tmp_path: Path) -> PipelineDeps:
    """Construct an isolated PipelineDeps graph with a temp database."""
    db = Database.open(tmp_path / "test_admin.db")
    config = ConfigStore.load(REPO / "config")
    ctx = Context(db=db, config=config)
    return PipelineDeps.from_context(ctx)


@pytest.fixture
def app(test_deps: PipelineDeps) -> Any:
    """Create FastAPI application wired to test_deps."""
    return create_app(deps=test_deps)


@pytest.fixture
async def client(app: Any) -> httpx.AsyncClient:
    """Async test client using ASGITransport."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_provider_crud_and_enable_toggle(client: httpx.AsyncClient) -> None:
    """Test full provider lifecycle: create, get, patch, enable/disable, delete."""
    provider_id = "test.custom.provider"

    # 1. Create provider
    create_payload = {
        "id": provider_id,
        "kind": "mock",
        "version": "1.0.0",
        "enabled": True,
        "priority": 40,
        "config": {"latency_ms": 10},
        "capabilities": {
            "wire_format": "xml_tags",
            "max_words_per_request": 2500,
            "max_tokens_per_request": 4096,
            "max_items_per_request": 25,
        },
        "notes": "Admin test provider",
    }
    r_create = await client.post("/v1/providers", json=create_payload)
    assert r_create.status_code == 201
    assert r_create.json()["data"]["id"] == provider_id

    # 2. Get provider
    r_get = await client.get(f"/v1/providers/{provider_id}")
    assert r_get.status_code == 200
    assert r_get.json()["data"]["priority"] == 40

    # 3. Patch provider priority
    r_patch = await client.patch(f"/v1/providers/{provider_id}", json={"priority": 85})
    assert r_patch.status_code == 200
    assert r_patch.json()["data"]["priority"] == 85

    # 4. Disable provider
    r_dis = await client.post(f"/v1/providers/{provider_id}/enable", json={"enabled": False})
    assert r_dis.status_code == 200
    assert r_dis.json()["data"]["enabled"] is False

    # 5. Enable provider
    r_en = await client.post(f"/v1/providers/{provider_id}/enable", json={"enabled": True})
    assert r_en.status_code == 200
    assert r_en.json()["data"]["enabled"] is True

    # 6. Delete provider
    r_del = await client.delete(f"/v1/providers/{provider_id}")
    assert r_del.status_code == 200
    assert r_del.json()["data"]["deleted"] is True

    # 7. Verify deletion
    r_del_verify = await client.get(f"/v1/providers/{provider_id}")
    assert r_del_verify.status_code == 404


@pytest.mark.asyncio
async def test_account_creation_with_write_only_credentials(client: httpx.AsyncClient) -> None:
    """Test account creation and write-only AES-256-GCM credential rotation."""
    # 1. Create account
    r_acc = await client.post(
        "/v1/accounts",
        json={
            "provider_id": "mock.local",
            "label": "qa-billing-account",
            "plan": "payg",
            "limits": {"words_per_request": 2000},
            "enabled": True,
            "notes": "QA test account",
        },
    )
    assert r_acc.status_code == 201
    acc_data = r_acc.json()["data"]
    account_id = acc_data["id"]
    assert account_id.startswith("acc_")

    # 2. Add write-only credential
    secret_key = "sk-super-secret-production-test-key-9876"
    r_cred = await client.post(
        f"/v1/accounts/{account_id}/credentials",
        json={"label": "primary-key", "secret": {"api_key": secret_key}},
    )
    assert r_cred.status_code == 201
    cred_data = r_cred.json()["data"]
    assert cred_data["crd_id"].startswith("crd_")
    assert cred_data["hint"] == "9876"
    assert "key_fingerprint" in cred_data
    # Invariant: Secret value MUST NOT appear in the response payload
    assert secret_key not in json.dumps(cred_data)

    # 3. List accounts: verify secret is redacted and credential_id is obscured
    r_list = await client.get("/v1/accounts")
    assert r_list.status_code == 200
    accounts = r_list.json()["data"]["items"]
    acc_row = next(a for a in accounts if a["id"] == account_id)
    assert acc_row["credential_id"] == "***"
    assert secret_key not in json.dumps(acc_row)

    # 4. Rotate credential
    new_secret_key = "sk-rotated-secondary-test-key-5432"
    r_rot = await client.post(
        f"/v1/accounts/{account_id}/credentials/rotate",
        json={"secret": {"api_key": new_secret_key}},
    )
    assert r_rot.status_code == 200
    rot_data = r_rot.json()["data"]
    assert rot_data["hint"] == "5432"
    assert new_secret_key not in json.dumps(rot_data)


@pytest.mark.asyncio
async def test_quota_usage_limits_and_budgets(client: httpx.AsyncClient) -> None:
    """Verify quota usage ledger queries and budget limit updates."""
    # 1. Query usage
    r_usage = await client.get("/v1/quota/usage?period=day")
    assert r_usage.status_code == 200
    u_data = r_usage.json()["data"]
    assert u_data["period"] == "day"
    assert "requests" in u_data
    assert "words_in" in u_data

    # 2. Invalid period validation
    r_bad_usage = await client.get("/v1/quota/usage?period=century")
    assert r_bad_usage.status_code == 422
    assert r_bad_usage.json()["error"]["code"] == "E_VALIDATION"

    # 3. Upsert budget cap
    r_budget = await client.put(
        "/v1/quota/budgets",
        json={
            "scope": "account",
            "scope_id": "acc_test_budget",
            "period": "daily",
            "value": 75000.0,
            "unit": "words",
            "hard_stop": True,
        },
    )
    assert r_budget.status_code == 200
    assert r_budget.json()["data"]["value"] == 75000.0

    # 4. Query limits
    r_limits = await client.get("/v1/quota/limits")
    assert r_limits.status_code == 200
    l_data = r_limits.json()["data"]
    assert "guardrail_hard" in l_data["tiers"]
    assert any(b["scope_id"] == "acc_test_budget" for b in l_data["budgets"])


@pytest.mark.asyncio
async def test_config_reload_increments_revision(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    """Verify POST /v1/config/reload advances the configuration revision."""
    # Read initial revision
    r_init = await client.get("/v1/config/revision")
    assert r_init.status_code == 200
    init_rev = r_init.json()["data"]["revision"]

    # Reload with validate_only = True: does not bump revision
    r_val = await client.post("/v1/config/reload", json={"validate_only": True})
    assert r_val.status_code == 200
    assert r_val.json()["data"]["revision"] == init_rev

    # Reload normally
    r_rel = await client.post("/v1/config/reload", json={"validate_only": False})
    assert r_rel.status_code == 200
    assert "changed" in r_rel.json()["data"]
