"""Documents and passages route handlers (API.md §2.2)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request

from aesp.api.deps import (
    check_if_match,
    get_config,
    get_db,
    get_orchestrator,
    get_request_id,
    verify_scope,
)
from aesp.api.envelope import format_iso, make_response
from aesp.api.schemas import IngestJsonRequest, PassageRerunRequest
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import ConflictError, NotFoundError, ValidationError
from aesp.core.ids import new_id
from aesp.core.models import BatchState
from aesp.pipeline.orchestrator import Orchestrator

router = APIRouter(prefix="/v1", tags=["documents"])


@router.post("/documents/ingest", dependencies=[Depends(verify_scope("write"))])
async def ingest_document(
    request: Request,
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Ingest a document from JSON payload or multipart form upload."""
    req_id = get_request_id(request)
    content_type = request.headers.get("content-type", "")

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload_file = form.get("file")
        if not upload_file or not hasattr(upload_file, "read"):
            raise ValidationError(
                "Missing 'file' upload in multipart form data",
                issues=[{"field": "file", "message": "file is required"}],
            )
        profile = str(form.get("profile", "default"))
        kind = str(form.get("kind", "ai_writing"))

        file_bytes = await upload_file.read()
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(file_bytes)
            tmp_path = Path(tmp.name)

        try:
            doc, passages = orchestrator.ingest(tmp_path, profile=profile, kind=kind)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()
    else:
        try:
            body_dict = await request.json()
            req_model = IngestJsonRequest.model_validate(body_dict)
        except Exception as exc:
            raise ValidationError(
                f"Invalid ingest JSON body: {exc}",
                issues=[{"field": "body", "message": str(exc)}],
            ) from exc

        doc, passages = orchestrator.ingest(
            req_model.path,
            profile=req_model.profile,
            kind=req_model.kind,
        )

    total_words = sum(len(p.text.split()) for p in passages)
    data = {
        "doc_id": doc.id,
        "passages": len(passages),
        "words": total_words,
        "report": doc.extraction_report,
    }
    return make_response(data, status_code=202, request_id=req_id, revision=config.revision)


@router.get("/documents/{doc_id}", dependencies=[Depends(verify_scope("read"))])
def get_document(
    doc_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Fetch document metadata and extraction report."""
    req_id = get_request_id(request)
    row = db.one(
        "SELECT id, source, kind, profile, pages, created_at, extraction_report FROM documents WHERE id = ?",
        (doc_id,),
    )
    if row is None:
        raise NotFoundError("document", doc_id)

    report = json.loads(row["extraction_report"]) if row["extraction_report"] else {}
    data = {
        "id": row["id"],
        "source": row["source"],
        "kind": row["kind"],
        "profile": row["profile"],
        "pages": row["pages"],
        "created_at": row["created_at"],
        "extraction_report": report,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.get("/documents/{doc_id}/passages", dependencies=[Depends(verify_scope("read"))])
def list_document_passages(
    doc_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
    page: Annotated[int | None, Query(ge=1)] = None,
    status: Annotated[str | None, Query()] = None,
    order_after: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    """List a document's passages filtered by page, status, and ULID cursor."""
    req_id = get_request_id(request)
    doc_exists = db.scalar("SELECT count(*) FROM documents WHERE id = ?", (doc_id,))
    if not doc_exists:
        raise NotFoundError("document", doc_id)

    query = """
        SELECT id, doc_id, ord, page, bbox, text, refined_text, context_before, context_after,
               highlight, approval_state, revision
        FROM passages
        WHERE doc_id = ?
    """
    params: list[Any] = [doc_id]

    if page is not None:
        query += " AND page = ?"
        params.append(page)

    if order_after:
        query += " AND id > ?"
        params.append(order_after)

    query += " ORDER BY id ASC LIMIT ?"
    params.append(limit + 1)

    rows = db.query(query, params)
    items: list[dict[str, Any]] = []

    for r in rows[:limit]:
        pas_id = r["id"]
        # Fetch segments for passage
        seg_rows = db.query(
            "SELECT id, passage_id, ord, span_start, span_end, text, status, score, reasons, rerun_count "
            "FROM segments WHERE passage_id = ? ORDER BY ord ASC",
            (pas_id,),
        )
        segments = [
            {
                "id": sr["id"],
                "passage_id": sr["passage_id"],
                "order": sr["ord"],
                "text": sr["text"],
                "char_span": [sr["span_start"], sr["span_end"]],
                "status": sr["status"],
                "score": sr["score"],
                "reasons": json.loads(sr["reasons"]) if sr["reasons"] else [],
                "rerun_count": sr["rerun_count"],
            }
            for sr in seg_rows
        ]

        if status and not any(s["status"] == status for s in segments):
            continue

        bbox_raw = json.loads(r["bbox"]) if r["bbox"] else [0.0, 0.0, 0.0, 0.0]
        hl_raw = json.loads(r["highlight"]) if r["highlight"] else {}

        items.append({
            "id": r["id"],
            "doc_id": r["doc_id"],
            "order": r["ord"],
            "page": r["page"],
            "bbox": bbox_raw,
            "text": r["text"],
            "refined_text": r["refined_text"],
            "context_before": r["context_before"],
            "context_after": r["context_after"],
            "highlight": hl_raw,
            "segments": segments,
        })

    next_order_after = items[-1]["id"] if len(rows) > limit and items else None
    data = {
        "items": items,
        "next_order_after": next_order_after,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.get("/passages/{passage_id}", dependencies=[Depends(verify_scope("read"))])
def get_passage(
    passage_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Fetch single passage with its ordered segments."""
    req_id = get_request_id(request)
    r = db.one(
        "SELECT id, doc_id, ord, page, bbox, text, refined_text, context_before, context_after, highlight "
        "FROM passages WHERE id = ?",
        (passage_id,),
    )
    if r is None:
        raise NotFoundError("passage", passage_id)

    seg_rows = db.query(
        "SELECT id, passage_id, ord, span_start, span_end, text, status, score, reasons, rerun_count "
        "FROM segments WHERE passage_id = ? ORDER BY ord ASC",
        (passage_id,),
    )
    segments = [
        {
            "id": sr["id"],
            "passage_id": sr["passage_id"],
            "order": sr["ord"],
            "text": sr["text"],
            "char_span": [sr["span_start"], sr["span_end"]],
            "status": sr["status"],
            "score": sr["score"],
            "reasons": json.loads(sr["reasons"]) if sr["reasons"] else [],
            "rerun_count": sr["rerun_count"],
        }
        for sr in seg_rows
    ]

    bbox_raw = json.loads(r["bbox"]) if r["bbox"] else [0.0, 0.0, 0.0, 0.0]
    hl_raw = json.loads(r["highlight"]) if r["highlight"] else {}

    data = {
        "id": r["id"],
        "doc_id": r["doc_id"],
        "order": r["ord"],
        "page": r["page"],
        "bbox": bbox_raw,
        "text": r["text"],
        "refined_text": r["refined_text"],
        "context_before": r["context_before"],
        "context_after": r["context_after"],
        "highlight": hl_raw,
        "segments": segments,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/passages/{passage_id}/rerun", dependencies=[Depends(verify_scope("write"))])
def rerun_passage(
    passage_id: str,
    body: PassageRerunRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
    if_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Plan a selective segment-level rerun batch for a passage (SPEC-00 §8)."""
    req_id = get_request_id(request)
    p_row = db.one(
        "SELECT doc_id, text, revision FROM passages WHERE id = ?",
        (passage_id,),
    )
    if p_row is None:
        raise NotFoundError("passage", passage_id)

    pas_rev = int(p_row["revision"])
    check_if_match(pas_rev, if_match, "passage", passage_id)

    # Fetch segments
    seg_rows = db.query(
        "SELECT id, status, score, rerun_count, text FROM segments WHERE passage_id = ? ORDER BY ord ASC",
        (passage_id,),
    )
    if not seg_rows:
        raise NotFoundError("segments for passage", passage_id)

    sel = body.selector
    selected_seg_ids: list[str] = []
    total_words = 0

    max_reruns = int(config.data.get("postedit", {}).get("max_reruns_per_segment", 3))

    for s in seg_rows:
        sid = s["id"]
        rerun_count = int(s["rerun_count"])
        include = False

        if sel.segment_ids is not None and sid in sel.segment_ids or sel.only_flagged and s["status"] in ("flagged", "failed", "pending") or sel.score_below is not None and s["score"] is not None and float(s["score"]) < sel.score_below or sel.segment_ids is None and not sel.only_flagged and sel.score_below is None:
            include = True

        if include:
            if rerun_count >= max_reruns:
                raise ConflictError(
                    f"Segment {sid} reached maximum rerun limit ({max_reruns})",
                    **{"from": s["status"], "to": "rerun", "segment_id": sid, "rerun_count": rerun_count},
                )
            selected_seg_ids.append(sid)
            total_words += len(str(s["text"]).split())

    if not selected_seg_ids:
        # Default to all segments if none matched
        for s in seg_rows:
            selected_seg_ids.append(s["id"])
            total_words += len(str(s["text"]).split())

    # Increment rerun_count for selected segments
    for sid in selected_seg_ids:
        db.execute("UPDATE segments SET rerun_count = rerun_count + 1 WHERE id = ?", (sid,))

    # Find or infer provider and account
    doc_id = p_row["doc_id"]
    job_row = db.one("SELECT id, provider_id, account_id FROM jobs WHERE doc_id = ? ORDER BY created_at DESC LIMIT 1", (doc_id,))
    provider_id = body.provider_id or (job_row["provider_id"] if job_row else "mock.local")
    account_id = body.account_id or (job_row["account_id"] if job_row else "acc_default")
    job_id = job_row["id"] if job_row else new_id("job")

    batch_id = new_id("batch")
    now_str = format_iso()

    with db.transaction():
        db.execute(
            """
            INSERT INTO batches (id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, job_id, provider_id, account_id, BatchState.PLANNED.value, total_words, 0, None, now_str),
        )
        item_id = new_id("item")
        db.execute(
            """
            INSERT INTO batch_items (id, batch_id, passage_id, segment_ids, words, escaped_delimiters, ord, wire_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (item_id, batch_id, passage_id, json.dumps(selected_seg_ids), total_words, 0, 0, "item_000"),
        )
        # Bump passage revision
        db.execute(
            "UPDATE passages SET approval_state = 'rerun_requested', revision = revision + 1 WHERE id = ?",
            (passage_id,),
        )

    data = {
        "passage_id": passage_id,
        "batch_id": batch_id,
        "selected_segments": selected_seg_ids,
        "estimated_words": total_words,
    }
    return make_response(data, status_code=202, request_id=req_id, revision=pas_rev + 1)
