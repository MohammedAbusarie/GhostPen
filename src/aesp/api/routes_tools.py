"""Agent Tool Bridge: generated schemas and dispatch execution (SPEC-00 §11, API.md §6)."""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from aesp.api.deps import (
    get_config,
    get_db,
    get_deps,
    get_orchestrator,
    get_quota,
    get_request_id,
    verify_scope,
)
from aesp.api.envelope import make_response
from aesp.api.routes_admin import check_provider_health, get_quota_usage
from aesp.api.routes_approvals import decide_approval, get_approval
from aesp.api.routes_batches import dispatch_batch, recover_batch
from aesp.api.routes_documents import list_document_passages
from aesp.api.routes_jobs import create_job, export_job, get_job
from aesp.api.schemas import (
    AgentToolCallRequest,
    ApprovalDecideRequest,
    BatchDispatchResponseData,
    BatchRecoverRequest,
    BatchRecoverResponseData,
    CreateJobToolInput,
    DecideApprovalResponseData,
    DecideApprovalToolInput,
    DispatchBatchToolInput,
    ExportJobResponseData,
    ExportJobToolInput,
    GetApprovalToolInput,
    GetJobToolInput,
    IngestResponseData,
    IngestToolInput,
    JobCreateRequest,
    JobExportRequest,
    JobResponseData,
    ListPassagesToolInput,
    PassageRerunRequest,
    PassageRerunResponseData,
    PassageRerunSelector,
    PassagesResponseData,
    ProviderHealthResponseData,
    ProviderHealthToolInput,
    QuotaUsageResponseData,
    QuotaUsageToolInput,
    RecoverBatchToolInput,
    RerunPassagesToolInput,
)
from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import NotFoundError, ValidationError
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator
from aesp.quota import QuotaLedger

router = APIRouter(prefix="/v1", tags=["agent"])

# --------------------------------------------------------------------------------------
# Dynamic Tool Registry Generation from Pydantic Models
# --------------------------------------------------------------------------------------

_TOOL_DEFINITIONS = [
    {
        "name": "ingest_document",
        "description": "Extract highlighted passages from a PDF and split each passage into sentence segments.",
        "input_model": IngestToolInput,
        "returns_model": IngestResponseData,
        "examples": [{"arguments": {"path": "fixtures/paper_a_v5_humanized_opus.pdf", "profile": "default", "kind": "ai_writing"}}],
    },
    {
        "name": "list_passages",
        "description": "List a document's passages filtered by page, segment status, and ULID cursor.",
        "input_model": ListPassagesToolInput,
        "returns_model": PassagesResponseData,
        "examples": [{"arguments": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "status": "flagged"}}],
    },
    {
        "name": "create_job",
        "description": "Create a refinement job for an ingested document and plan batches.",
        "input_model": CreateJobToolInput,
        "returns_model": JobResponseData,
        "examples": [{"arguments": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9"}}],
    },
    {
        "name": "get_job",
        "description": "Poll job state, batch counts, approval counts, and terminal error.",
        "input_model": GetJobToolInput,
        "returns_model": JobResponseData,
        "examples": [{"arguments": {"job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9"}}],
    },
    {
        "name": "dispatch_batch",
        "description": "Reserve quota, call provider adapter, reassemble wire framing, and evaluate segments.",
        "input_model": DispatchBatchToolInput,
        "returns_model": BatchDispatchResponseData,
        "examples": [{"arguments": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9"}}],
    },
    {
        "name": "recover_batch",
        "description": "Reassemble a needs_recovery batch without re-calling the provider.",
        "input_model": RecoverBatchToolInput,
        "returns_model": BatchRecoverResponseData,
        "examples": [{"arguments": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "strategy": "structural"}}],
    },
    {
        "name": "rerun_passages",
        "description": "Plan a selective segment-level rerun batch for a passage.",
        "input_model": RerunPassagesToolInput,
        "returns_model": PassageRerunResponseData,
        "examples": [{"arguments": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "selector": {"only_flagged": True}}}],
    },
    {
        "name": "get_approval",
        "description": "Fetch the ApprovalPayload for a passage.",
        "input_model": GetApprovalToolInput,
        "returns_model": DecideApprovalResponseData,
        "examples": [{"arguments": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9"}}],
    },
    {
        "name": "decide_approval",
        "description": "Record a human or agent approval decision on a passage.",
        "input_model": DecideApprovalToolInput,
        "returns_model": DecideApprovalResponseData,
        "examples": [{"arguments": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "decision": "approved", "revision": 2}}],
    },
    {
        "name": "export_job",
        "description": "Render approved passages into an output file and transition the job to completed.",
        "input_model": ExportJobToolInput,
        "returns_model": ExportJobResponseData,
        "examples": [{"arguments": {"job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "format": "json"}}],
    },
    {
        "name": "provider_health",
        "description": "Probe adapter health and latency.",
        "input_model": ProviderHealthToolInput,
        "returns_model": ProviderHealthResponseData,
        "examples": [{"arguments": {"provider_id": "mock.local"}}],
    },
    {
        "name": "quota_usage",
        "description": "Query SQL ledger views for consumption in period.",
        "input_model": QuotaUsageToolInput,
        "returns_model": QuotaUsageResponseData,
        "examples": [{"arguments": {"period": "day", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9"}}],
    },
]


def generate_tool_catalogue() -> list[dict[str, Any]]:
    """Dynamically generate tool schemas from Pydantic models (model_json_schema)."""
    tools = []
    for defn in _TOOL_DEFINITIONS:
        in_schema = defn["input_model"].model_json_schema()
        in_schema.pop("title", None)
        ret_schema = defn["returns_model"].model_json_schema()
        ret_schema.pop("title", None)

        tool_obj = {
            "name": defn["name"],
            "description": defn["description"],
            "input_schema": in_schema,
            "returns": ret_schema,
            "examples": defn["examples"],
            "version": "1.0.0",
            "deprecated": False,
        }
        tools.append(tool_obj)
    return tools


@router.get("/agent/tools", dependencies=[Depends(verify_scope("read"))])
def list_agent_tools(
    request: Request,
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Return provider-neutral tool definitions generated from REST Pydantic models (SPEC-00 §11)."""
    req_id = get_request_id(request)
    tools = generate_tool_catalogue()
    data = {"tools": tools}
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/agent/tools/{tool_name}/call", dependencies=[Depends(verify_scope("write"))])
async def call_agent_tool(
    tool_name: str,
    body: AgentToolCallRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    deps: Annotated[PipelineDeps, Depends(get_deps)],
    orchestrator: Annotated[Orchestrator, Depends(get_orchestrator)],
    quota: Annotated[QuotaLedger, Depends(get_quota)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Invoke a tool by name with arguments and return standard AESP envelope."""
    req_id = get_request_id(request)
    defn = next((t for t in _TOOL_DEFINITIONS if t["name"] == tool_name), None)
    if defn is None:
        raise NotFoundError("tool", tool_name)

    # Validate arguments through Pydantic model
    try:
        validated_input = defn["input_model"].model_validate(body.arguments)
    except Exception as exc:
        raise ValidationError(
            f"Invalid arguments for tool {tool_name!r}: {exc}",
            issues=[{"field": "arguments", "message": str(exc)}],
        ) from exc

    args = validated_input.model_dump()

    # Route dispatching
    if tool_name == "ingest_document":
        doc, passages = orchestrator.ingest(args["path"], profile=args["profile"], kind=args["kind"])
        total_words = sum(len(p.text.split()) for p in passages)
        result_data = {
            "doc_id": doc.id,
            "passages": len(passages),
            "words": total_words,
            "report": doc.extraction_report,
        }

    elif tool_name == "list_passages":
        resp = list_document_passages(
            doc_id=args["doc_id"],
            request=request,
            db=db,
            config=config,
            page=args.get("page"),
            status=args.get("status"),
            order_after=args.get("order_after"),
            limit=args.get("limit", 50),
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "create_job":
        req_body = JobCreateRequest(
            doc_id=args["doc_id"],
            provider_id=args["provider_id"],
            account_id=args["account_id"],
            options=args.get("options", {}),
        )
        resp = create_job(
            body=req_body,
            request=request,
            db=db,
            deps=deps,
            orchestrator=orchestrator,
            quota=quota,
            config=config,
            allow_overage=args.get("allow_overage", False),
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "get_job":
        resp = get_job(job_id=args["job_id"], request=request, db=db, config=config)
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "dispatch_batch":
        resp = await dispatch_batch(
            batch_id=args["batch_id"],
            request=request,
            db=db,
            deps=deps,
            orchestrator=orchestrator,
            quota=quota,
            config=config,
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "recover_batch":
        recover_body = BatchRecoverRequest(strategy=args.get("strategy", "structural"))
        resp = recover_batch(
            batch_id=args["batch_id"],
            body=recover_body,
            request=request,
            db=db,
            orchestrator=orchestrator,
            config=config,
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "rerun_passages":
        from aesp.api.routes_documents import rerun_passage
        rerun_body = PassageRerunRequest(
            selector=PassageRerunSelector.model_validate(args["selector"]),
            provider_id=args.get("provider_id"),
            account_id=args.get("account_id"),
        )
        resp = rerun_passage(
            passage_id=args["passage_id"],
            body=rerun_body,
            request=request,
            db=db,
            config=config,
            if_match=None,
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "get_approval":
        resp = get_approval(passage_id=args["passage_id"], request=request, db=db, config=config)
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "decide_approval":
        decide_body = ApprovalDecideRequest(
            decision=args["decision"],
            edit_ids=args.get("edit_ids"),
        )
        rev = args.get("revision")
        if_match_hdr = f'"{rev}"' if rev is not None else None
        resp = decide_approval(
            passage_id=args["passage_id"],
            body=decide_body,
            request=request,
            db=db,
            orchestrator=orchestrator,
            config=config,
            if_match=if_match_hdr,
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "export_job":
        export_body = JobExportRequest(
            format=args.get("format", "json"),
            out_path=args.get("out_path"),
        )
        resp = export_job(
            job_id=args["job_id"],
            body=export_body,
            request=request,
            db=db,
            orchestrator=orchestrator,
            config=config,
            if_match=None,
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "provider_health":
        resp = await check_provider_health(
            provider_id=args["provider_id"],
            request=request,
            registry=deps.registry,
            config=config,
        )
        result_data = json.loads(resp.body)["data"]

    elif tool_name == "quota_usage":
        resp = get_quota_usage(
            request=request,
            period=args.get("period", "day"),
            db=db,
            config=config,
            account_id=args.get("account_id"),
            provider_id=args.get("provider_id"),
        )
        result_data = json.loads(resp.body)["data"]

    else:
        raise NotFoundError("tool", tool_name)

    return make_response(result_data, request_id=req_id, revision=config.revision)
