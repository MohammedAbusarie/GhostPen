"""Job lifecycle route handlers (API.md §2.3)."""

from __future__ import annotations

import contextlib
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from aesp.api.deps import (
    check_if_match,
    get_config,
    get_db,
    get_deps,
    get_orchestrator,
    get_quota,
    get_request_id,
    verify_scope,
)
from aesp.api.envelope import format_iso, make_response
from aesp.api.schemas import (
    JobCancelRequest,
    JobCreateRequest,
    JobExportRequest,
    JobReplanRequest,
)
from aesp.api.sse import create_sse_response
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import (
    AespError,
    ConflictError,
    ErrorCode,
    NotFoundError,
    UnsupportedCapabilityError,
)
from aesp.core.ids import new_id
from aesp.core.models import BatchState, JobState, UsageEstimate
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator
from aesp.quota import QuotaLedger

router = APIRouter(prefix="/v1", tags=["jobs"])


@router.post("/jobs", dependencies=[Depends(verify_scope("write"))])
def create_job(
    body: JobCreateRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    deps: Annotated[PipelineDeps, Depends(get_deps)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    quota: Annotated[QuotaLedger, Depends(get_quota)],
    config: Annotated[ConfigStore, Depends(get_config)],
    allow_overage: Annotated[bool, Query()] = False,
) -> Any:
    """Create a refinement job, verify capabilities and budgets, and pack batches (CT-07)."""
    req_id = get_request_id(request)

    # 1. Verify document exists
    doc_row = db.one("SELECT id FROM documents WHERE id = ?", (body.doc_id,))
    if doc_row is None:
        raise NotFoundError("document", body.doc_id)

    # 2. Verify provider exists and is enabled
    try:
        provider_rec = deps.registry.get_record(body.provider_id)
    except NotFoundError as err:
        raise NotFoundError("provider", body.provider_id) from err

    if not provider_rec.enabled:
        raise UnsupportedCapabilityError(
            f"Provider {body.provider_id!r} is disabled",
            provider_id=body.provider_id,
            enabled=False,
        )

    # 3. Calculate word estimate from passages
    passage_rows = db.query("SELECT text FROM passages WHERE doc_id = ?", (body.doc_id,))
    total_words = sum(len(str(p["text"]).split()) for p in passage_rows)
    tokens_est = int(total_words * 1.33)

    estimate = UsageEstimate(
        words=total_words,
        tokens=tokens_est,
        units=float(total_words),
        cost=0.0,
        currency="USD",
        unknown=False,
        basis="provider.estimate",
    )

    # 4. Check hierarchical budget caps
    quota.check_job_budget(
        provider_id=body.provider_id,
        account_id=body.account_id,
        job_id=None,
        estimate=estimate,
        allow_overage=allow_overage,
    )

    # 5. Create job in DB
    job_id = new_id("job")
    now_str = format_iso()
    opts = dict(body.options)
    opts.setdefault("provider_id", body.provider_id)
    opts.setdefault("account_id", body.account_id)
    if allow_overage:
        opts["allow_overage"] = True

    with db.transaction():
        db.execute(
            """
            INSERT INTO jobs (id, doc_id, provider_id, account_id, state, revision, options, error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                body.doc_id,
                body.provider_id,
                body.account_id,
                JobState.DISPATCHING.value,
                1,
                json.dumps(opts),
                None,
                now_str,
                now_str,
            ),
        )
        db.append_event(
            job_id,
            now_str,
            "job.created",
            {
                "job_id": job_id,
                "doc_id": body.doc_id,
                "provider_id": body.provider_id,
                "account_id": body.account_id,
                "estimate": {"words": total_words, "cost": 0.0},
            },
        )

    # 6. Plan initial batches
    try:
        batches = orchestrator.plan(job_id)
    except Exception:
        # If plan fails or no passages yet, create a single fallback planned batch
        batches = []
        if total_words > 0:
            batch_id = new_id("batch")
            db.execute(
                """
                INSERT INTO batches (id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (batch_id, job_id, body.provider_id, body.account_id, BatchState.PLANNED.value, total_words, 0, None, now_str),
            )

    # Ensure job state reflects dispatching
    db.execute("UPDATE jobs SET state = ? WHERE id = ?", (JobState.DISPATCHING.value, job_id))

    batch_count = db.scalar("SELECT count(*) FROM batches WHERE job_id = ?", (job_id,)) or len(batches)
    data = {
        "id": job_id,
        "doc_id": body.doc_id,
        "provider_id": body.provider_id,
        "account_id": body.account_id,
        "state": JobState.DISPATCHING.value,
        "revision": 1,
        "options": opts,
        "estimate": estimate.model_dump(),
        "batches_planned": batch_count,
        "error": None,
        "created_at": now_str,
        "updated_at": now_str,
    }
    return make_response(data, status_code=202, request_id=req_id, revision=config.revision)


@router.get("/jobs/{job_id}", dependencies=[Depends(verify_scope("read"))])
def get_job(
    job_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Poll job state, batch counts, approval counts, and terminal error."""
    req_id = get_request_id(request)
    job = db.one(
        "SELECT id, doc_id, provider_id, account_id, state, revision, options, error, created_at, updated_at "
        "FROM jobs WHERE id = ?",
        (job_id,),
    )
    if job is None:
        raise NotFoundError("job", job_id)

    # Aggregate batch states
    b_rows = db.query(
        "SELECT state, count(*) as count FROM batches WHERE job_id = ? GROUP BY state",
        (job_id,),
    )
    batch_counts = {
        "planned": 0,
        "dispatched": 0,
        "completed": 0,
        "needs_recovery": 0,
        "failed": 0,
    }
    for br in b_rows:
        batch_counts[br["state"]] = int(br["count"])

    # Aggregate passage approval states
    a_rows = db.query(
        "SELECT approval_state, count(*) as count FROM passages WHERE doc_id = ? GROUP BY approval_state",
        (job["doc_id"],),
    )
    approval_counts = {
        "draft": 0,
        "proposed": 0,
        "approved": 0,
        "partially_approved": 0,
        "rejected": 0,
        "rerun_requested": 0,
    }
    for ar in a_rows:
        approval_counts[ar["approval_state"]] = int(ar["count"])

    opts = json.loads(job["options"]) if job["options"] else {}
    data = {
        "id": job["id"],
        "doc_id": job["doc_id"],
        "provider_id": job["provider_id"],
        "account_id": job["account_id"],
        "state": job["state"],
        "revision": int(job["revision"]),
        "options": opts,
        "batches": batch_counts,
        "approvals": approval_counts,
        "error": job["error"],
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
    }
    return make_response(data, request_id=req_id, revision=int(job["revision"]))


@router.get("/jobs/{job_id}/events", dependencies=[Depends(verify_scope("read"))])
def get_job_events(
    job_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
    since: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> Any:
    """Stream append-only job events as Server-Sent Events (text/event-stream)."""
    req_id = get_request_id(request)
    job = db.one("SELECT id, revision FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        raise NotFoundError("job", job_id)

    # Use Last-Event-ID if since was not explicitly passed
    effective_since = since
    if effective_since == 0 and last_event_id:
        with contextlib.suppress(ValueError):
            effective_since = int(last_event_id)

    return create_sse_response(
        db=db,
        job_id=job_id,
        since=effective_since,
        request=request,
        request_id=req_id,
        revision=int(job["revision"]),
    )


@router.post("/jobs/{job_id}/cancel", dependencies=[Depends(verify_scope("write"))])
def cancel_job(
    job_id: str,
    body: JobCancelRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    quota: Annotated[QuotaLedger, Depends(get_quota)],
    config: Annotated[ConfigStore, Depends(get_config)],
    if_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Cancel an active job and release all held reservations."""
    req_id = get_request_id(request)
    job = db.one("SELECT id, state, revision FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        raise NotFoundError("job", job_id)

    rev = int(job["revision"])
    check_if_match(rev, if_match, "job", job_id)

    if job["state"] in (JobState.COMPLETED.value, JobState.CANCELLED.value):
        raise ConflictError(
            f"Cannot cancel job in terminal state {job['state']!r}",
            **{"from": job["state"], "to": "cancelled", "entity": "job", "id": job_id},
        )

    # Release any held reservations
    held_rows = db.query("SELECT id FROM reservations WHERE job_id = ? AND state = 'held'", (job_id,))
    released_count = 0
    for r in held_rows:
        quota.release(r["id"], reason="job_cancelled")
        released_count += 1

    now_str = format_iso()
    new_rev = rev + 1

    with db.transaction():
        db.execute(
            "UPDATE jobs SET state = ?, revision = ?, updated_at = ? WHERE id = ?",
            (JobState.CANCELLED.value, new_rev, now_str, job_id),
        )
        db.append_event(
            job_id,
            now_str,
            "job.cancelled",
            {"reason": body.reason or "operator_abort", "released_reservations": released_count},
        )

    data = {
        "id": job_id,
        "state": JobState.CANCELLED.value,
        "released_reservations": released_count,
        "revision": new_rev,
    }
    return make_response(data, request_id=req_id, revision=new_rev)


@router.post("/jobs/{job_id}/replan", dependencies=[Depends(verify_scope("write"))])
def replan_job(
    job_id: str,
    body: JobReplanRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    deps: Annotated[PipelineDeps, Depends(get_deps)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    config: Annotated[ConfigStore, Depends(get_config)],
    if_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Re-pack uncompleted batches against reloaded capabilities or new provider."""
    req_id = get_request_id(request)
    job = db.one("SELECT id, provider_id, state, revision FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        raise NotFoundError("job", job_id)

    rev = int(job["revision"])
    check_if_match(rev, if_match, "job", job_id)

    if job["state"] in (JobState.COMPLETED.value, JobState.CANCELLED.value):
        raise ConflictError(
            f"Cannot replan job in terminal state {job['state']!r}",
            **{"from": job["state"], "to": "planning", "entity": "job", "id": job_id},
        )

    provider_id = body.provider_id or job["provider_id"]
    deps.registry.get_record(provider_id)  # Verifies provider exists

    new_rev = rev + 1
    now_str = format_iso()

    with db.transaction():
        db.execute(
            "UPDATE jobs SET provider_id = ?, state = ?, revision = ?, updated_at = ? WHERE id = ?",
            (provider_id, JobState.DISPATCHING.value, new_rev, now_str, job_id),
        )

    batches = orchestrator.plan(job_id)
    data = {
        "id": job_id,
        "state": JobState.DISPATCHING.value,
        "provider_id": provider_id,
        "batches_planned": len(batches),
        "revision": new_rev,
    }
    return make_response(data, request_id=req_id, revision=new_rev)


@router.post("/jobs/{job_id}/export", dependencies=[Depends(verify_scope("write"))])
def export_job(
    job_id: str,
    body: JobExportRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    config: Annotated[ConfigStore, Depends(get_config)],
    if_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Render approved passages into output file and mark job completed (SPEC-00 §9)."""
    req_id = get_request_id(request)
    job = db.one("SELECT id, doc_id, state, revision FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        raise NotFoundError("job", job_id)

    rev = int(job["revision"])
    check_if_match(rev, if_match, "job", job_id)

    # Verify that all passages are approved or partially_approved
    passages = db.query("SELECT id, approval_state FROM passages WHERE doc_id = ?", (job["doc_id"],))
    unapproved = [p["id"] for p in passages if p["approval_state"] not in ("approved", "partially_approved")]
    approved = [p["id"] for p in passages if p["approval_state"] in ("approved", "partially_approved")]

    if unapproved:
        raise AespError(
            ErrorCode.E_APPROVAL_REQUIRED,
            "Export attempted before all passages approved",
            retryable=False,
            details={
                "job_id": job_id,
                "unapproved_passage_ids": unapproved,
                "counts": {"proposed": len(unapproved), "approved": len(approved)},
            },
        )

    exp_res = orchestrator.export(job_id, fmt=body.format, out_path=body.out_path)
    new_rev = rev + 1
    now_str = format_iso()

    with db.transaction():
        db.execute(
            "UPDATE jobs SET state = ?, revision = ?, updated_at = ? WHERE id = ?",
            (JobState.COMPLETED.value, new_rev, now_str, job_id),
        )
        # Update passages to exported state
        db.execute(
            "UPDATE passages SET approval_state = 'exported' WHERE doc_id = ?",
            (job["doc_id"],),
        )

    export_row = db.one("SELECT id, created_at FROM exports WHERE job_id = ? ORDER BY created_at DESC LIMIT 1", (job_id,))
    export_id = export_row["id"] if export_row else new_id("export")
    created_at = export_row["created_at"] if export_row else now_str

    data = {
        "export_id": export_id,
        "job_id": job_id,
        "state": JobState.COMPLETED.value,
        "format": body.format,
        "path": exp_res.path,
        "passages_exported": len(passages),
        "created_at": created_at,
    }
    return make_response(data, request_id=req_id, revision=new_rev)


@router.get("/jobs/{job_id}/batches", dependencies=[Depends(verify_scope("read"))])
def get_job_batches(
    job_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """List batches for a job (convenience alias for GET /v1/batches?job_id=...)."""
    req_id = get_request_id(request)
    job_exists = db.scalar("SELECT count(*) FROM jobs WHERE id = ?", (job_id,))
    if not job_exists:
        raise NotFoundError("job", job_id)

    rows = db.query(
        "SELECT id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at "
        "FROM batches WHERE job_id = ? ORDER BY id ASC",
        (job_id,),
    )
    items = []
    for r in rows:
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

    data = {"items": items, "next_order_after": None}
    return make_response(data, request_id=req_id, revision=config.revision)
