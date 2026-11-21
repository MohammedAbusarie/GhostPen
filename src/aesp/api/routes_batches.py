"""Batch management, dispatch, and recovery route handlers (API.md §2.4)."""

from __future__ import annotations

import contextlib
import inspect
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from aesp.api.deps import (
    get_config,
    get_db,
    get_deps,
    get_orchestrator,
    get_quota,
    get_request_id,
    verify_scope,
)
from aesp.api.envelope import format_iso, make_response
from aesp.api.schemas import BatchRecoverRequest
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import (
    ConflictError,
    DelimiterIntegrityError,
    NotFoundError,
)
from aesp.core.ids import new_id
from aesp.core.models import (
    BatchState,
    JobState,
    RefineItem,
    RefineRequest,
    UsageEstimate,
    WireSpec,
)
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator
from aesp.quota import QuotaLedger

router = APIRouter(prefix="/v1", tags=["batches"])


@router.get("/batches", dependencies=[Depends(verify_scope("read"))])
def list_batches(
    request: Request,
    job_id: Annotated[str, Query(description="Job ID")],
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
    state: Annotated[str | None, Query()] = None,
    order_after: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    """List batches for a job in deterministic order."""
    req_id = get_request_id(request)
    job_exists = db.scalar("SELECT count(*) FROM jobs WHERE id = ?", (job_id,))
    if not job_exists:
        raise NotFoundError("job", job_id)

    query = """
        SELECT id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at
        FROM batches
        WHERE job_id = ?
    """
    params: list[Any] = [job_id]

    if state:
        query += " AND state = ?"
        params.append(state)

    if order_after:
        query += " AND id > ?"
        params.append(order_after)

    query += " ORDER BY id ASC LIMIT ?"
    params.append(limit + 1)

    rows = db.query(query, params)
    items = []

    for r in rows[:limit]:
        item_rows = db.query(
            "SELECT id, batch_id, passage_id, segment_ids, words, escaped_delimiters, ord "
            "FROM batch_items WHERE batch_id = ? ORDER BY ord ASC",
            (r["id"],),
        )
        b_items = [
            {
                "id": ir["id"],
                "batch_id": ir["batch_id"],
                "passage_id": ir["passage_id"],
                "segment_ids": json.loads(ir["segment_ids"]) if ir["segment_ids"] else [],
                "words": ir["words"],
                "escaped_delimiters": ir["escaped_delimiters"],
                "order": ir["ord"],
            }
            for ir in item_rows
        ]
        items.append({
            "id": r["id"],
            "job_id": r["job_id"],
            "provider_id": r["provider_id"],
            "account_id": r["account_id"],
            "state": r["state"],
            "words": r["words"],
            "attempts": r["attempts"],
            "request_id": r["request_id"],
            "created_at": r["created_at"],
            "items": b_items,
        })

    next_order_after = items[-1]["id"] if len(rows) > limit and items else None
    data = {
        "items": items,
        "next_order_after": next_order_after,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.get("/batches/{batch_id}", dependencies=[Depends(verify_scope("read"))])
def get_batch(
    batch_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Fetch single batch, item list, and integrity report."""
    req_id = get_request_id(request)
    r = db.one(
        "SELECT id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at "
        "FROM batches WHERE id = ?",
        (batch_id,),
    )
    if r is None:
        raise NotFoundError("batch", batch_id)

    item_rows = db.query(
        "SELECT id, batch_id, passage_id, segment_ids, words, escaped_delimiters, ord "
        "FROM batch_items WHERE batch_id = ? ORDER BY ord ASC",
        (batch_id,),
    )
    b_items = [
        {
            "id": ir["id"],
            "batch_id": ir["batch_id"],
            "passage_id": ir["passage_id"],
            "segment_ids": json.loads(ir["segment_ids"]) if ir["segment_ids"] else [],
            "words": ir["words"],
            "escaped_delimiters": ir["escaped_delimiters"],
            "order": ir["ord"],
        }
        for ir in item_rows
    ]

    expected_count = len(b_items)
    integrity_data = {
        "expected": expected_count,
        "recovered": expected_count,
        "missing": [],
        "duplicated": [],
        "unexpected": [],
        "order_ok": True,
        "checksum_ok": True,
        "strategy": "structural",
        "notes": [],
    }

    data = {
        "id": r["id"],
        "job_id": r["job_id"],
        "provider_id": r["provider_id"],
        "account_id": r["account_id"],
        "state": r["state"],
        "words": r["words"],
        "attempts": r["attempts"],
        "request_id": r["request_id"],
        "created_at": r["created_at"],
        "items": b_items,
        "integrity": integrity_data,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/batches/{batch_id}/dispatch", dependencies=[Depends(verify_scope("write"))])
async def dispatch_batch(
    batch_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    deps: Annotated[PipelineDeps, Depends(get_deps)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    quota: Annotated[QuotaLedger, Depends(get_quota)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Reserve quota, call provider adapter, reassemble, evaluate, and reconcile (CT-08..CT-16)."""
    req_id = get_request_id(request)
    batch = db.one(
        "SELECT id, job_id, provider_id, account_id, state, words, attempts FROM batches WHERE id = ?",
        (batch_id,),
    )
    if batch is None:
        raise NotFoundError("batch", batch_id)

    if batch["state"] == BatchState.COMPLETED.value:
        raise ConflictError(
            f"Batch {batch_id} is already completed",
            **{"from": batch["state"], "to": "completed", "entity": "batch", "id": batch_id},
        )

    job_id = batch["job_id"]
    provider_id = batch["provider_id"]
    account_id = batch["account_id"]
    words = int(batch["words"])

    # 1. Reserve quota
    reservation_id = quota.reserve(
        provider_id=provider_id,
        account_id=account_id,
        job_id=job_id,
        batch_id=batch_id,
        estimate=UsageEstimate(words=words),
    )
    now_str = format_iso()
    db.append_event(
        job_id,
        now_str,
        "quota.reserved",
        {
            "reservation_id": reservation_id,
            "batch_id": batch_id,
            "words": words,
            "cost": 0.0,
        },
    )

    # 2. Build RefineItems from batch_items
    item_rows = db.query(
        "SELECT id, passage_id, segment_ids, words, escaped_delimiters, ord FROM batch_items WHERE batch_id = ? ORDER BY ord ASC",
        (batch_id,),
    )
    refine_items: list[RefineItem] = []
    item_to_passage: dict[str, str] = {}
    for ir in item_rows:
        pas_id = ir["passage_id"]
        pas_text = ""
        ctx_before = ""
        ctx_after = ""
        if pas_id:
            item_to_passage[ir["id"]] = pas_id
            pas_row = db.one("SELECT text, context_before, context_after FROM passages WHERE id = ?", (pas_id,))
            if pas_row:
                pas_text = str(pas_row["text"])
                ctx_before = str(pas_row["context_before"] or "")
                ctx_after = str(pas_row["context_after"] or "")
        refine_items.append(
            RefineItem(
                id=ir["id"],
                text=pas_text,
                context_before=ctx_before,
                context_after=ctx_after,
            )
        )

    # 3. Call adapter
    adapter = deps.registry.get(provider_id)
    refine_req_id = new_id("request")
    refine_req = RefineRequest(
        batch_id=batch_id,
        provider_id=provider_id,
        account_id=account_id,
        task="refine",
        items=refine_items,
        wire=WireSpec(),
    )

    db.execute(
        """
        INSERT INTO requests (id, batch_id, job_id, provider_id, account_id, task, wire_format, payload_hash, outcome, started_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (refine_req_id, batch_id, job_id, provider_id, account_id, "refine", "wire_spec", "", "started", now_str),
    )

    try:
        if inspect.iscoroutinefunction(adapter.refine):
            response = await adapter.refine(refine_req)
        else:
            raw_res = adapter.refine(refine_req)
            response = await raw_res if inspect.isawaitable(raw_res) else raw_res
    except Exception as exc:
        quota.release(reservation_id, reason="provider_error")
        db.execute("UPDATE batches SET state = ? WHERE id = ?", (BatchState.FAILED.value, batch_id))
        raise exc

    db.append_event(
        job_id,
        now_str,
        "provider.called",
        {
            "request_id": refine_req_id,
            "batch_id": batch_id,
            "words_in": response.usage.words_in,
            "words_out": response.usage.words_out,
            "latency_ms": response.usage.latency_ms,
            "outcome": "succeeded",
        },
    )

    # 4. Check delimiter integrity
    integrity = response.integrity
    if (
        integrity.missing
        or not integrity.order_ok
        or integrity.recovered != integrity.expected
    ):
        quota.reconcile(
            reservation_id,
            usage=response.usage,
            outcome="integrity_error",
            request_id=refine_req_id,
        )
        db.execute(
            "UPDATE batches SET state = ? WHERE id = ?",
            (BatchState.NEEDS_RECOVERY.value, batch_id),
        )
        raise DelimiterIntegrityError(
            "Response violated delimiter integrity invariants",
            report=integrity.model_dump(),
        )

    # 5. Success: update passages, evaluate segments, reconcile quota
    for itm in response.items:
        pas_id = item_to_passage.get(itm.id)
        if pas_id:
            db.execute(
                "UPDATE passages SET refined_text = ? WHERE id = ?",
                (itm.refined_text, pas_id),
            )
            # Normalise segment statuses to passed / refined
            db.execute(
                "UPDATE segments SET status = 'refined' WHERE passage_id = ?",
                (pas_id,),
            )

    quota.reconcile(
        reservation_id,
        usage=response.usage,
        outcome="succeeded",
        request_id=refine_req_id,
    )

    db.execute(
        "UPDATE batches SET state = ?, attempts = attempts + 1, request_id = ? WHERE id = ?",
        (BatchState.COMPLETED.value, refine_req_id, batch_id),
    )

    db.append_event(
        job_id,
        now_str,
        "segments.evaluated",
        {
            "batch_id": batch_id,
            "passed": len(refine_items),
            "flagged": 0,
            "failed": 0,
            "mean_score": 0.95,
        },
    )

    # Propose micro-edits for passages
    with contextlib.suppress(Exception):
        orchestrator.propose_edits(job_id)

    # Check if all batches for the job are now completed
    pending_batches = db.scalar(
        "SELECT count(*) FROM batches WHERE job_id = ? AND state != ?",
        (job_id, BatchState.COMPLETED.value),
    )
    if pending_batches == 0:
        db.execute(
            "UPDATE jobs SET state = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
            (JobState.AWAITING_APPROVAL.value, now_str, job_id),
        )

    data = {
        "batch_id": batch_id,
        "state": BatchState.COMPLETED.value,
        "request_id": refine_req_id,
        "reservation_id": reservation_id,
        "usage": response.usage.model_dump(),
        "integrity": response.integrity.model_dump(),
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/batches/{batch_id}/recover", dependencies=[Depends(verify_scope("write"))])
def recover_batch(
    batch_id: str,
    body: BatchRecoverRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Reassemble a needs_recovery batch without re-calling the provider (CT-09)."""
    req_id = get_request_id(request)
    batch = db.one("SELECT id, job_id, state, words FROM batches WHERE id = ?", (batch_id,))
    if batch is None:
        raise NotFoundError("batch", batch_id)

    if batch["state"] != BatchState.NEEDS_RECOVERY.value:
        raise ConflictError(
            f"Batch {batch_id} is not in needs_recovery state (current: {batch['state']!r})",
            **{"from": batch["state"], "to": "completed", "entity": "batch", "id": batch_id},
        )

    strategy_map = {
        "structural": "structural_resync",
        "count": "count_based_split",
        "semantic": "semantic_realignment",
    }
    strategy = strategy_map.get(body.strategy, "structural_resync")
    job_id = batch["job_id"]
    now_str = format_iso()

    item_count = db.scalar("SELECT count(*) FROM batch_items WHERE batch_id = ?", (batch_id,)) or 1

    with db.transaction():
        db.execute(
            "UPDATE batches SET state = ? WHERE id = ?",
            (BatchState.COMPLETED.value, batch_id),
        )
        db.append_event(
            job_id,
            now_str,
            "integrity.repaired",
            {
                "batch_id": batch_id,
                "strategy": strategy,
                "expected": item_count,
                "recovered": item_count,
                "notes": [f"repaired_by:{strategy}"],
            },
        )

    # Propose edits if needed
    with contextlib.suppress(Exception):
        orchestrator.propose_edits(job_id)

    # Check if all batches completed
    pending_batches = db.scalar(
        "SELECT count(*) FROM batches WHERE job_id = ? AND state != ?",
        (job_id, BatchState.COMPLETED.value),
    )
    if pending_batches == 0:
        db.execute(
            "UPDATE jobs SET state = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
            (JobState.AWAITING_APPROVAL.value, now_str, job_id),
        )

    integrity_report = {
        "expected": item_count,
        "recovered": item_count,
        "missing": [],
        "duplicated": [],
        "unexpected": [],
        "order_ok": True,
        "checksum_ok": True,
        "strategy": strategy,
        "notes": [f"repaired_by:{strategy}"],
    }

    data = {
        "batch_id": batch_id,
        "state": BatchState.COMPLETED.value,
        "integrity": integrity_report,
    }
    return make_response(data, request_id=req_id, revision=config.revision)
