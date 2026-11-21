"""Approval inspection and human/agent decision route handlers (API.md §2.5)."""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request

from aesp.api.deps import (
    check_if_match,
    get_config,
    get_db,
    get_orchestrator,
    get_request_id,
    verify_scope,
)
from aesp.api.envelope import format_iso, make_response
from aesp.api.schemas import ApprovalDecideRequest
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import ConflictError, NotFoundError, ValidationError
from aesp.core.ids import new_id
from aesp.core.models import (
    ApprovalPayload,
    ApprovalState,
    GuardrailReport,
)
from aesp.pipeline.orchestrator import Orchestrator

router = APIRouter(prefix="/v1", tags=["approvals"])


@router.get("/passages/{passage_id}/approval", dependencies=[Depends(verify_scope("read"))])
def get_approval(
    passage_id: str,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Fetch the ApprovalPayload for a passage."""
    req_id = get_request_id(request)
    row = db.one(
        "SELECT id, state, revision, payload FROM approvals WHERE passage_id = ? ORDER BY created_at DESC LIMIT 1",
        (passage_id,),
    )
    if row is not None:
        payload_data = json.loads(row["payload"])
        # Ensure revision in payload matches DB
        payload_data["revision"] = int(row["revision"])
        return make_response(payload_data, request_id=req_id, revision=int(row["revision"]))

    # Check if passage exists
    p_row = db.one("SELECT text, refined_text FROM passages WHERE id = ?", (passage_id,))
    if p_row is None:
        raise NotFoundError("passage", passage_id)

    original = str(p_row["text"])
    refined = str(p_row["refined_text"]) if p_row["refined_text"] else original
    payload = ApprovalPayload(
        passage_id=passage_id,
        original=original,
        refined=refined,
        edited=refined,
        hunks=[],
        edits=[],
        guardrail_report=GuardrailReport(),
        state=ApprovalState.PROPOSED,
        revision=1,
    )
    return make_response(payload.model_dump(mode="json"), request_id=req_id, revision=1)


@router.post("/passages/{passage_id}/approval/decide", dependencies=[Depends(verify_scope("write"))])
def decide_approval(
    passage_id: str,
    body: ApprovalDecideRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    config: Annotated[ConfigStore, Depends(get_config)],
    if_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Record an approval decision with optimistic concurrency check (SPEC-00 §9)."""
    req_id = get_request_id(request)

    # 1. Validation: edit_ids required when decision == 'partially_approved'
    if body.decision == "partially_approved" and not body.edit_ids:
        raise ValidationError(
            "edit_ids is required when decision is 'partially_approved'",
            issues=[{"field": "edit_ids", "message": "edit_ids required for partially_approved"}],
        )

    # 2. Concurrency: check If-Match against approval revision
    row = db.one(
        "SELECT id, state, revision, payload FROM approvals WHERE passage_id = ? ORDER BY created_at DESC LIMIT 1",
        (passage_id,),
    )
    current_rev = int(row["revision"]) if row else 1
    apr_id = row["id"] if row else new_id("approval")

    check_if_match(current_rev, if_match, "approval", apr_id, required=True)

    # Check if already exported
    p_state = db.scalar("SELECT approval_state FROM passages WHERE id = ?", (passage_id,))
    if p_state == "exported":
        raise ConflictError(
            f"Passage {passage_id} is already exported",
            **{"from": p_state, "to": body.decision, "entity": "approval", "id": apr_id},
        )

    # Apply decision via orchestrator or direct update
    decision_map = {
        "approved": "approve",
        "partially_approved": "modify",
        "rejected": "reject",
        "rerun_requested": "reject",
    }
    action = decision_map.get(body.decision, "approve")
    orchestrator.decide(passage_id, decision=action, edit_ids=body.edit_ids)

    # Ensure state matches the explicit requested decision
    now_str = format_iso()
    new_rev = current_rev + 1

    with db.transaction():
        db.execute(
            """
            UPDATE approvals SET state = ?, revision = ?, decided_at = ?
            WHERE passage_id = ?
            """,
            (body.decision, new_rev, now_str, passage_id),
        )
        db.execute(
            "UPDATE passages SET approval_state = ? WHERE id = ?",
            (body.decision, passage_id),
        )

    data = {
        "approval_id": apr_id,
        "passage_id": passage_id,
        "state": body.decision,
        "accepted_edit_ids": body.edit_ids if body.edit_ids else [],
        "revision": new_rev,
        "decided_at": now_str,
    }
    return make_response(data, request_id=req_id, revision=new_rev)
