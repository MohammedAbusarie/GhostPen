"""Pydantic schemas for the agent-facing REST API and agent tool bridge (SPEC-00 §11)."""

from __future__ import annotations

from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class StrictApiBase(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


# --------------------------------------------------------------------------------------
# Envelopes
# --------------------------------------------------------------------------------------


class MetaEnvelope(StrictApiBase):
    request_id: str = Field(description="Unique request identifier in req_<ULID> format")
    revision: int = Field(description="Active configuration or aggregate revision number")


class SuccessEnvelope(StrictApiBase, Generic[T]):
    ok: Literal[True] = True
    data: T
    meta: MetaEnvelope


class ErrorIssue(StrictApiBase):
    field: str
    level: str = "error"
    message: str


class ErrorObject(StrictApiBase):
    code: str
    message: str
    retryable: bool
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str


class ErrorEnvelope(StrictApiBase):
    ok: Literal[False] = False
    error: ErrorObject


# --------------------------------------------------------------------------------------
# Health & Meta
# --------------------------------------------------------------------------------------


class HealthData(StrictApiBase):
    ok: bool = True
    version: str = "0.1.0"
    db_schema: int = 1
    uptime_s: float


class ConfigReloadRequest(StrictApiBase):
    validate_only: bool = False


class ConfigReloadData(StrictApiBase):
    revision: int
    changed: list[str] = Field(default_factory=list)


class ConfigRevisionData(StrictApiBase):
    revision: int
    digest: str
    at: str


# --------------------------------------------------------------------------------------
# Documents & Passages
# --------------------------------------------------------------------------------------


class IngestJsonRequest(StrictApiBase):
    path: str = Field(description="Absolute or relative path to PDF file")
    profile: str = Field(default="default", description="Ingest extraction profile")
    kind: str = Field(default="ai_writing", description="Document kind")


class IngestResponseData(StrictApiBase):
    doc_id: str
    passages: int
    words: int
    report: dict[str, Any] = Field(default_factory=dict)


class DocumentResponseData(StrictApiBase):
    id: str
    source: str
    kind: str
    profile: str
    pages: int
    created_at: str
    extraction_report: dict[str, Any] = Field(default_factory=dict)


class PassagesResponseData(StrictApiBase):
    items: list[dict[str, Any]]
    next_order_after: str | None = None


class PassageRerunSelector(StrictApiBase):
    only_flagged: bool | None = None
    score_below: float | None = None
    segment_ids: list[str] | None = None


class PassageRerunRequest(StrictApiBase):
    selector: PassageRerunSelector
    provider_id: str | None = None
    account_id: str | None = None


class PassageRerunResponseData(StrictApiBase):
    passage_id: str
    batch_id: str
    selected_segments: list[str]
    estimated_words: int


# --------------------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------------------


class JobCreateRequest(StrictApiBase):
    doc_id: str = Field(description="Document ID to process")
    provider_id: str = Field(description="Refinement provider ID")
    account_id: str = Field(description="Account ID for billing/quota")
    options: dict[str, Any] = Field(default_factory=dict, description="Job configuration options")


class JobResponseData(StrictApiBase):
    id: str
    doc_id: str
    provider_id: str
    account_id: str
    state: str
    revision: int
    options: dict[str, Any] = Field(default_factory=dict)
    estimate: dict[str, Any] | None = None
    batches_planned: int | None = None
    batches: dict[str, int] | None = None
    approvals: dict[str, int] | None = None
    error: str | None = None
    created_at: str
    updated_at: str


class JobCancelRequest(StrictApiBase):
    reason: str | None = None


class JobCancelResponseData(StrictApiBase):
    id: str
    state: str
    released_reservations: int
    revision: int


class JobReplanRequest(StrictApiBase):
    provider_id: str | None = None


class JobReplanResponseData(StrictApiBase):
    id: str
    state: str
    provider_id: str
    batches_planned: int
    revision: int


class JobExportRequest(StrictApiBase):
    format: Literal["json", "markdown", "docx", "pdf_overlay"] = "json"
    out_path: str | None = None


class JobExportResponseData(StrictApiBase):
    export_id: str
    job_id: str
    state: str
    format: str
    path: str
    passages_exported: int
    created_at: str


ExportJobResponseData = JobExportResponseData


# --------------------------------------------------------------------------------------
# Batches
# --------------------------------------------------------------------------------------


class BatchListResponseData(StrictApiBase):
    items: list[dict[str, Any]]
    next_order_after: str | None = None


class BatchResponseData(StrictApiBase):
    id: str
    job_id: str
    provider_id: str
    account_id: str
    state: str
    words: int
    attempts: int
    request_id: str | None = None
    created_at: str
    items: list[dict[str, Any]] = Field(default_factory=list)
    integrity: dict[str, Any] | None = None


class BatchDispatchResponseData(StrictApiBase):
    batch_id: str
    state: str
    request_id: str | None = None
    reservation_id: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    integrity: dict[str, Any] = Field(default_factory=dict)


class BatchRecoverRequest(StrictApiBase):
    strategy: Literal["structural", "count", "semantic"] = "structural"


class BatchRecoverResponseData(StrictApiBase):
    batch_id: str
    state: str
    integrity: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------------------
# Approvals
# --------------------------------------------------------------------------------------


class ApprovalDecideRequest(StrictApiBase):
    decision: Literal["approved", "partially_approved", "rejected", "rerun_requested"]
    edit_ids: list[str] | None = None


class ApprovalDecideResponseData(StrictApiBase):
    approval_id: str
    passage_id: str
    state: str
    accepted_edit_ids: list[str] | None = None
    revision: int
    decided_at: str


DecideApprovalResponseData = ApprovalDecideResponseData


# --------------------------------------------------------------------------------------
# Admin: Providers, Accounts, Quota
# --------------------------------------------------------------------------------------


class ProviderCreateRequest(StrictApiBase):
    id: str
    kind: str
    version: str = "0.1.0"
    enabled: bool = True
    priority: int = 0
    config: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""


class ProviderPatchRequest(StrictApiBase):
    enabled: bool | None = None
    priority: int | None = None
    config: dict[str, Any] | None = None
    capabilities: dict[str, Any] | None = None
    notes: str | None = None


class ProviderEnableRequest(StrictApiBase):
    enabled: bool = True


class ProviderHealthResponseData(StrictApiBase):
    provider_id: str
    ok: bool
    latency_ms: float
    checked_at: str
    detail: str


class AccountCreateRequest(StrictApiBase):
    provider_id: str
    label: str
    plan: str = "default"
    limits: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    notes: str = ""


class AccountPatchRequest(StrictApiBase):
    label: str | None = None
    plan: str | None = None
    limits: dict[str, Any] | None = None
    enabled: bool | None = None
    notes: str | None = None


class CredentialCreateRequest(StrictApiBase):
    label: str
    secret: dict[str, Any] = Field(description="Write-only credential payload")


class CredentialRotateRequest(StrictApiBase):
    secret: dict[str, Any] | None = Field(default=None, description="Optional new secret dictionary")


class CredentialResponseData(StrictApiBase):
    crd_id: str
    account_id: str
    hint: str
    key_fingerprint: str
    rotated_at: str


class QuotaUsageResponseData(StrictApiBase):
    period: str
    period_key: str
    account_id: str | None = None
    provider_id: str | None = None
    requests: int = 0
    words_in: int = 0
    words_out: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    units_billed: float = 0.0
    cost: float = 0.0


class QuotaBudgetRequest(StrictApiBase):
    scope: str
    scope_id: str
    period: str
    value: float
    unit: Literal["words", "tokens", "cost", "requests"]
    hard_stop: bool = True


# --------------------------------------------------------------------------------------
# 12 Agent Tool Bridge Schemas (Generated for OpenAI / Anthropic / MCP)
# --------------------------------------------------------------------------------------


class IngestToolInput(StrictApiBase):
    path: str = Field(description="Filesystem path to source document")
    profile: str = Field(default="default", description="Ingest extraction profile")
    kind: str = Field(default="ai_writing", description="Document category")


class ListPassagesToolInput(StrictApiBase):
    doc_id: str = Field(description="Document ID")
    page: int | None = Field(default=None, description="Page number filter")
    status: str | None = Field(default=None, description="Segment status filter")
    order_after: str | None = Field(default=None, description="ULID pagination cursor")
    limit: int = Field(default=50, ge=1, le=200, description="Items limit")


class CreateJobToolInput(StrictApiBase):
    doc_id: str = Field(description="Document ID to refine")
    provider_id: str = Field(description="Provider identifier")
    account_id: str = Field(description="Account identifier")
    options: dict[str, Any] = Field(default_factory=dict, description="Job options")
    allow_overage: bool = Field(default=False, description="Permit budget overage")


class GetJobToolInput(StrictApiBase):
    job_id: str = Field(description="Job ID")


class DispatchBatchToolInput(StrictApiBase):
    batch_id: str = Field(description="Batch ID to dispatch")


class RecoverBatchToolInput(StrictApiBase):
    batch_id: str = Field(description="Batch ID to recover")
    strategy: Literal["structural", "count", "semantic"] = Field(
        default="structural", description="Recovery strategy"
    )


class RerunPassagesToolInput(StrictApiBase):
    passage_id: str = Field(description="Passage ID to rerun")
    selector: dict[str, Any] = Field(description="Selector dict with criteria or segment_ids")
    provider_id: str | None = Field(default=None, description="Optional override provider")
    account_id: str | None = Field(default=None, description="Optional override account")


class GetApprovalToolInput(StrictApiBase):
    passage_id: str = Field(description="Passage ID")


class DecideApprovalToolInput(StrictApiBase):
    passage_id: str = Field(description="Passage ID")
    decision: Literal["approved", "partially_approved", "rejected", "rerun_requested"] = Field(
        description="Approval decision"
    )
    revision: int = Field(description="Current passage revision number")
    edit_ids: list[str] | None = Field(default=None, description="Selected edit IDs for partial approval")


class ExportJobToolInput(StrictApiBase):
    job_id: str = Field(description="Job ID to export")
    format: Literal["json", "markdown", "docx", "pdf_overlay"] = Field(
        default="json", description="Target format"
    )
    out_path: str | None = Field(default=None, description="Optional target file path")


class ProviderHealthToolInput(StrictApiBase):
    provider_id: str = Field(description="Provider ID to probe")


class QuotaUsageToolInput(StrictApiBase):
    period: Literal["day", "month"] = Field(default="day", description="Usage window")
    account_id: str | None = Field(default=None, description="Optional account ID filter")
    provider_id: str | None = Field(default=None, description="Optional provider ID filter")


class AgentToolCallRequest(StrictApiBase):
    arguments: dict[str, Any] = Field(default_factory=dict)
