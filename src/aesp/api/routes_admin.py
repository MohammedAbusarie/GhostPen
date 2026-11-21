"""Administrative routes: providers, billing accounts, secrets, and quota (API.md §2.6)."""

from __future__ import annotations

import contextlib
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from aesp.api.deps import (
    get_config,
    get_db,
    get_registry,
    get_request_id,
    get_vault,
    verify_scope,
)
from aesp.api.envelope import format_iso, make_response
from aesp.api.schemas import (
    AccountCreateRequest,
    AccountPatchRequest,
    CredentialCreateRequest,
    CredentialRotateRequest,
    ProviderCreateRequest,
    ProviderEnableRequest,
    ProviderPatchRequest,
    QuotaBudgetRequest,
)
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import NotFoundError, ValidationError
from aesp.core.ids import new_id
from aesp.core.models import ProviderCapabilities, ProviderRecord
from aesp.providers import ProviderRegistry
from aesp.secrets import SecretVault

router = APIRouter(prefix="/v1", tags=["admin"])


# --------------------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------------------


@router.get("/providers", dependencies=[Depends(verify_scope("read"))])
def list_providers(
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """List registered providers."""
    req_id = get_request_id(request)
    records = registry.list()
    items = [r.model_dump(mode="json") for r in records]
    data = {"items": items, "next_order_after": None}
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/providers", dependencies=[Depends(verify_scope("admin"))])
def create_provider(
    body: ProviderCreateRequest,
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Register a new provider record at runtime."""
    req_id = get_request_id(request)
    caps = ProviderCapabilities.model_validate(body.capabilities)
    now = registry.clock.now()

    record = ProviderRecord(
        id=body.id,
        kind=body.kind,
        version=body.version,
        enabled=body.enabled,
        priority=body.priority,
        config=body.config,
        capabilities=caps,
        created_at=now,
        updated_at=now,
        notes=body.notes,
    )
    saved = registry.upsert(record)
    return make_response(saved.model_dump(mode="json"), status_code=201, request_id=req_id, revision=config.revision)


@router.get("/providers/{provider_id}", dependencies=[Depends(verify_scope("read"))])
def get_provider(
    provider_id: str,
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Inspect a provider record."""
    req_id = get_request_id(request)
    record = registry.get_record(provider_id)
    return make_response(record.model_dump(mode="json"), request_id=req_id, revision=config.revision)


@router.patch("/providers/{provider_id}", dependencies=[Depends(verify_scope("admin"))])
def patch_provider(
    provider_id: str,
    body: ProviderPatchRequest,
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Update priority, capabilities, config, or notes for a provider."""
    req_id = get_request_id(request)
    rec = registry.get_record(provider_id)

    updated_fields: dict[str, Any] = {"updated_at": registry.clock.now()}
    if body.enabled is not None:
        updated_fields["enabled"] = body.enabled
    if body.priority is not None:
        updated_fields["priority"] = body.priority
    if body.notes is not None:
        updated_fields["notes"] = body.notes
    if body.config is not None:
        merged_cfg = {**rec.config, **body.config}
        updated_fields["config"] = merged_cfg
    if body.capabilities is not None:
        merged_caps = {**rec.capabilities.model_dump(), **body.capabilities}
        updated_fields["capabilities"] = ProviderCapabilities.model_validate(merged_caps)

    updated_rec = rec.model_copy(update=updated_fields)
    saved = registry.upsert(updated_rec)
    return make_response(saved.model_dump(mode="json"), request_id=req_id, revision=config.revision)


@router.delete("/providers/{provider_id}", dependencies=[Depends(verify_scope("admin"))])
def delete_provider(
    provider_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Delete a provider, marking dependent active jobs as failed (CT-05)."""
    req_id = get_request_id(request)
    disabled_count = db.scalar(
        "SELECT count(*) FROM jobs WHERE provider_id = ? AND state NOT IN ('completed', 'failed', 'cancelled')",
        (provider_id,),
    ) or 0
    registry.remove(provider_id)
    data = {"id": provider_id, "deleted": True, "disabled_jobs": disabled_count}
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/providers/{provider_id}/health", dependencies=[Depends(verify_scope("read"))])
async def check_provider_health(
    provider_id: str,
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Probe adapter health."""
    req_id = get_request_id(request)
    health = await registry.health(provider_id, force_refresh=True)
    data = {
        "provider_id": provider_id,
        "ok": health.ok,
        "latency_ms": health.latency_ms,
        "checked_at": format_iso(health.checked_at),
        "detail": health.detail,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/providers/{provider_id}/enable", dependencies=[Depends(verify_scope("admin"))])
def enable_provider(
    provider_id: str,
    body: ProviderEnableRequest,
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Toggle provider enabled flag."""
    req_id = get_request_id(request)
    rec = registry.enable(provider_id, enabled=body.enabled)
    data = {
        "id": provider_id,
        "enabled": rec.enabled,
        "updated_at": format_iso(rec.updated_at),
    }
    return make_response(data, request_id=req_id, revision=config.revision)


# --------------------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------------------


@router.get("/accounts", dependencies=[Depends(verify_scope("read"))])
def list_accounts(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """List provider billing accounts with secrets redacted."""
    req_id = get_request_id(request)
    rows = db.query(
        "SELECT id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes FROM accounts ORDER BY id ASC"
    )
    items = []
    for r in rows:
        limits = json.loads(r["limits"]) if r["limits"] else {}
        items.append({
            "id": r["id"],
            "provider_id": r["provider_id"],
            "label": r["label"],
            "credential_id": "***" if r["credential_id"] else None,
            "plan": r["plan"],
            "enabled": bool(r["enabled"]),
            "limits": limits,
            "created_at": r["created_at"],
            "notes": r["notes"],
        })
    data = {"items": items}
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/accounts", dependencies=[Depends(verify_scope("admin"))])
def create_account(
    body: AccountCreateRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Create a new provider billing account."""
    req_id = get_request_id(request)
    acc_id = new_id("account")
    now_str = format_iso()

    db.execute(
        """
        INSERT INTO accounts (id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            acc_id,
            body.provider_id,
            body.label,
            None,
            body.plan,
            1 if body.enabled else 0,
            json.dumps(body.limits),
            now_str,
            body.notes,
        ),
    )
    data = {
        "id": acc_id,
        "provider_id": body.provider_id,
        "label": body.label,
        "credential_id": None,
        "plan": body.plan,
        "limits": body.limits,
        "enabled": body.enabled,
        "created_at": now_str,
        "notes": body.notes,
    }
    return make_response(data, status_code=201, request_id=req_id, revision=config.revision)


@router.patch("/accounts/{account_id}", dependencies=[Depends(verify_scope("admin"))])
def patch_account(
    account_id: str,
    body: AccountPatchRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Update billing account settings."""
    req_id = get_request_id(request)
    row = db.one("SELECT id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes FROM accounts WHERE id = ?", (account_id,))
    if row is None:
        raise NotFoundError("account", account_id)

    label = body.label if body.label is not None else row["label"]
    plan = body.plan if body.plan is not None else row["plan"]
    enabled = 1 if (body.enabled if body.enabled is not None else row["enabled"]) else 0
    notes = body.notes if body.notes is not None else row["notes"]
    limits = body.limits if body.limits is not None else (json.loads(row["limits"]) if row["limits"] else {})

    db.execute(
        """
        UPDATE accounts SET label = ?, plan = ?, enabled = ?, limits = ?, notes = ?
        WHERE id = ?
        """,
        (label, plan, enabled, json.dumps(limits), notes, account_id),
    )
    data = {
        "id": account_id,
        "provider_id": row["provider_id"],
        "label": label,
        "credential_id": "***" if row["credential_id"] else None,
        "plan": plan,
        "enabled": bool(enabled),
        "limits": limits,
        "created_at": row["created_at"],
        "notes": notes,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.delete("/accounts/{account_id}", dependencies=[Depends(verify_scope("admin"))])
def delete_account(
    account_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Delete an account."""
    req_id = get_request_id(request)
    row = db.one("SELECT id FROM accounts WHERE id = ?", (account_id,))
    if row is None:
        raise NotFoundError("account", account_id)

    db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    data = {"id": account_id, "deleted": True}
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/accounts/{account_id}/credentials", dependencies=[Depends(verify_scope("admin"))])
def create_credential(
    account_id: str,
    body: CredentialCreateRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    vault: Annotated[SecretVault, Depends(get_vault)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Write-only AES-256-GCM credential storage (secret is never returned)."""
    req_id = get_request_id(request)
    acc = db.one("SELECT id, provider_id FROM accounts WHERE id = ?", (account_id,))
    if acc is None:
        raise NotFoundError("account", account_id)

    crd_id = vault.put(acc["provider_id"], body.label, body.secret)
    db.execute("UPDATE accounts SET credential_id = ? WHERE id = ?", (crd_id, account_id))

    crd_row = db.one("SELECT id, hint, key_fingerprint, created_at, rotated_at FROM credentials WHERE id = ?", (crd_id,))
    rotated_at = crd_row["rotated_at"] or crd_row["created_at"]

    data = {
        "crd_id": crd_id,
        "account_id": account_id,
        "hint": crd_row["hint"],
        "key_fingerprint": crd_row["key_fingerprint"],
        "rotated_at": rotated_at,
    }
    return make_response(data, status_code=201, request_id=req_id, revision=config.revision)


@router.post("/accounts/{account_id}/credentials/rotate", dependencies=[Depends(verify_scope("admin"))])
def rotate_credential(
    account_id: str,
    body: CredentialRotateRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    vault: Annotated[SecretVault, Depends(get_vault)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Re-key credential with fresh nonce under current master key."""
    req_id = get_request_id(request)
    acc = db.one("SELECT id, provider_id, credential_id FROM accounts WHERE id = ?", (account_id,))
    if acc is None:
        raise NotFoundError("account", account_id)
    if not acc["credential_id"]:
        raise NotFoundError("credential for account", account_id)

    crd_id = acc["credential_id"]
    new_sec = body.secret if body.secret is not None else vault.get(crd_id)
    vault.rotate(crd_id, new_sec)

    crd_row = db.one("SELECT id, hint, key_fingerprint, created_at, rotated_at FROM credentials WHERE id = ?", (crd_id,))
    rotated_at = crd_row["rotated_at"] or crd_row["created_at"]

    data = {
        "crd_id": crd_id,
        "account_id": account_id,
        "hint": crd_row["hint"],
        "key_fingerprint": crd_row["key_fingerprint"],
        "rotated_at": rotated_at,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


# --------------------------------------------------------------------------------------
# Quota
# --------------------------------------------------------------------------------------


@router.get("/quota/usage", dependencies=[Depends(verify_scope("read"))])
def get_quota_usage(
    request: Request,
    period: Annotated[str, Query(description="day or month")],
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
    account_id: Annotated[str | None, Query()] = None,
    provider_id: Annotated[str | None, Query()] = None,
) -> Any:
    """Query SQL usage ledger aggregation views."""
    req_id = get_request_id(request)
    if period not in ("day", "month"):
        raise ValidationError(
            "Period must be 'day' or 'month'",
            issues=[{"field": "period", "message": "must be 'day' or 'month'"}],
        )

    now = format_iso()
    period_key = now[:10] if period == "day" else now[:7]

    view_name = f"v_usage_account_{period}" if account_id else f"v_usage_global_{period}"
    query = f"SELECT * FROM {view_name} WHERE period_key = ?"
    params: list[Any] = [period_key]

    if account_id:
        query += " AND account_id = ?"
        params.append(account_id)
    if provider_id and account_id:
        query += " AND provider_id = ?"
        params.append(provider_id)

    row = None
    with contextlib.suppress(Exception):
        row = db.one(query, params)

    if row is not None:
        data = {
            "period": period,
            "period_key": row["period_key"],
            "account_id": row.get("account_id", account_id),
            "provider_id": row.get("provider_id", provider_id),
            "requests": int(row["requests"]),
            "words_in": int(row["words_in"]),
            "words_out": int(row["words_out"]),
            "tokens_in": int(row["tokens_in"]),
            "tokens_out": int(row["tokens_out"]),
            "units_billed": float(row["units_billed"]),
            "cost": float(row["cost"]),
        }
    else:
        data = {
            "period": period,
            "period_key": period_key,
            "account_id": account_id,
            "provider_id": provider_id,
            "requests": 0,
            "words_in": 0,
            "words_out": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "units_billed": 0.0,
            "cost": 0.0,
        }

    return make_response(data, request_id=req_id, revision=config.revision)


@router.get("/quota/limits", dependencies=[Depends(verify_scope("read"))])
def get_quota_limits(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Inspect hierarchical caps and configured budgets."""
    req_id = get_request_id(request)
    rows = db.query("SELECT scope, scope_id, period, limit_value, unit, hard_stop, updated_at FROM budgets")
    budgets = [
        {
            "scope": r["scope"],
            "scope_id": r["scope_id"],
            "period": r["period"],
            "value": float(r["limit_value"]),
            "unit": r["unit"],
            "hard_stop": bool(r["hard_stop"]),
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]
    data = {
        "tiers": [
            "guardrail_hard",
            "provider_window",
            "account_daily",
            "account_monthly",
            "job_max",
            "global_monthly",
        ],
        "budgets": budgets,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.put("/quota/budgets", dependencies=[Depends(verify_scope("admin"))])
def set_quota_budget(
    body: QuotaBudgetRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Upsert a budget cap in the budgets table."""
    req_id = get_request_id(request)
    now_str = format_iso()

    db.execute(
        """
        INSERT INTO budgets (scope, scope_id, period, limit_value, unit, hard_stop, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(scope, scope_id, period) DO UPDATE SET
            limit_value = excluded.limit_value,
            unit = excluded.unit,
            hard_stop = excluded.hard_stop,
            updated_at = excluded.updated_at
        """,
        (
            body.scope,
            body.scope_id,
            body.period,
            body.value,
            body.unit,
            1 if body.hard_stop else 0,
            now_str,
        ),
    )
    data = {
        "scope": body.scope,
        "scope_id": body.scope_id,
        "period": body.period,
        "value": body.value,
        "unit": body.unit,
        "hard_stop": body.hard_stop,
        "updated_at": now_str,
    }
    return make_response(data, request_id=req_id, revision=config.revision)
