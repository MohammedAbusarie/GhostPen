"""Cross-boundary Pydantic models (SPEC-00 §5). The only types that cross a layer boundary."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


# --------------------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------------------


class SegmentStatus(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    FLAGGED = "flagged"
    REFINED = "refined"
    FAILED = "failed"
    SKIPPED = "skipped"


class JobState(StrEnum):
    CREATED = "created"
    PLANNING = "planning"
    DISPATCHING = "dispatching"
    EVALUATING = "evaluating"
    POST_EDITING = "post_editing"
    AWAITING_APPROVAL = "awaiting_approval"
    EXPORTING = "exporting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BatchState(StrEnum):
    PLANNED = "planned"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    NEEDS_RECOVERY = "needs_recovery"
    FAILED = "failed"


class ApprovalState(StrEnum):
    DRAFT = "draft"
    PROPOSED = "proposed"
    APPROVED = "approved"
    PARTIALLY_APPROVED = "partially_approved"
    REJECTED = "rejected"
    RERUN_REQUESTED = "rerun_requested"
    EXPORTED = "exported"


class WireFormat(StrEnum):
    XML_TAGS = "xml_tags"
    TAGGED_NUMERIC = "tagged_numeric"
    JSON_ARRAY = "json_array"
    OPAQUE_UUID = "opaque_uuid"
    CUSTOM = "custom"


ReasonCode = Literal["GRAMMAR", "TECH_TERM", "FACTUAL_ACCURACY", "CLARITY", "TYPO"]
EditOp = Literal["replace_token", "insert_token", "delete_token", "fix_punctuation", "fix_capitalisation"]


# --------------------------------------------------------------------------------------
# Document model
# --------------------------------------------------------------------------------------


class HighlightMeta(StrictModel):
    color: str = "unknown"
    rgb: tuple[float, float, float] | None = None
    extractor: str = "filled_rects"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class Segment(StrictModel):
    id: str
    passage_id: str
    order: int = Field(ge=0)
    text: str
    char_span: tuple[int, int]
    status: SegmentStatus = SegmentStatus.PENDING
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)
    rerun_count: int = 0


class Passage(StrictModel):
    id: str
    doc_id: str
    order: int = Field(ge=0)
    page: int = Field(ge=1)
    bbox: tuple[float, float, float, float]
    text: str
    refined_text: str | None = None
    context_before: str = ""
    context_after: str = ""
    highlight: HighlightMeta = Field(default_factory=HighlightMeta)
    segments: list[Segment] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def flagged(self) -> bool:
        return any(s.status is SegmentStatus.FLAGGED for s in self.segments)


class Document(StrictModel):
    id: str
    source: str
    kind: str = "ai_writing"
    profile: str
    pages: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    extraction_report: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------------------
# Provider contract
# --------------------------------------------------------------------------------------


class RateLimit(StrictModel):
    requests_per_minute: int = 0
    concurrent: int = 1
    burst: int = 1

    @field_validator("requests_per_minute", "concurrent", "burst")
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("must be >= 0")
        return v


class Pricing(StrictModel):
    unit: Literal["words", "tokens", "characters", "requests"] = "words"
    per_unit: float = 0.0
    currency: str = "USD"
    min_charge: float = 0.0


class Supports(StrictModel):
    json_mode: bool = False
    segment_status: bool = False
    streaming: bool = False
    temperature: bool = False
    system_prompt: bool = False


class DelimiterSpec(StrictModel):
    item_open: str = "<AESP_ITEM id=\"{id}\">"
    item_close: str = "</AESP_ITEM>"
    batch_open: str = "<AESP_BATCH id=\"{id}\" items=\"{n}\">"
    batch_close: str = "</AESP_BATCH>"


class RetryPolicy(StrictModel):
    max_attempts: int = Field(default=4, ge=1, le=10)
    backoff: Literal["none", "linear", "exponential_jitter"] = "exponential_jitter"
    base_ms: int = 500
    retry_on: list[str] = Field(default_factory=lambda: ["429", "500", "502", "503", "504", "timeout"])


class ProviderCapabilities(StrictModel):
    """Everything the planner needs; every field is data, never a constant in code."""

    wire_format: WireFormat = WireFormat.XML_TAGS
    max_words_per_request: int = 2000
    max_tokens_per_request: int = 4096
    max_items_per_request: int = 20
    rate_limit: RateLimit = Field(default_factory=RateLimit)
    pricing: Pricing = Field(default_factory=Pricing)
    supports: Supports = Field(default_factory=Supports)
    delimiters: DelimiterSpec = Field(default_factory=DelimiterSpec)
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    models: list[str] = Field(default_factory=list)
    default_model: str | None = None
    notes: str = ""


class ProviderHealth(StrictModel):
    ok: bool
    latency_ms: float | None = None
    checked_at: datetime = Field(default_factory=utcnow)
    detail: str = ""


class ConfigIssue(StrictModel):
    level: Literal["error", "warning"] = "error"
    field: str
    message: str


class Account(StrictModel):
    """A billing identity for one provider: limits live here, not in code."""

    id: str
    provider_id: str
    label: str
    credential_id: str | None = None
    plan: str = "default"
    limits: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    created_at: datetime = Field(default_factory=utcnow)
    notes: str = ""


class ProviderRecord(StrictModel):
    id: str
    kind: str
    version: str = "0.1.0"
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    capabilities: ProviderCapabilities = Field(default_factory=ProviderCapabilities)
    priority: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    notes: str = ""


# --------------------------------------------------------------------------------------
# Refinement wire types
# --------------------------------------------------------------------------------------


class WireSpec(StrictModel):
    """Resolved wire configuration recorded per request for audit and replay."""

    format: WireFormat = WireFormat.XML_TAGS
    batch_tag: str = ""
    item_open: str = ""
    item_close: str = ""
    salt: str = ""
    escaped_items: dict[str, int] = Field(default_factory=dict)


class RefineItem(StrictModel):
    id: str
    text: str
    context_before: str = ""
    context_after: str = ""
    instructions: str = ""
    target_style: str | None = None
    segments: list[str] = Field(default_factory=list)


class RefineRequest(StrictModel):
    batch_id: str
    provider_id: str
    account_id: str
    task: Literal["refine", "evaluate", "rerun"] = "refine"
    model: str | None = None
    instructions: str = ""
    items: list[RefineItem]
    wire: WireSpec = Field(default_factory=WireSpec)
    max_output_tokens: int | None = None
    temperature: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SegmentResult(StrictModel):
    id: str
    status: SegmentStatus = SegmentStatus.PASSED
    score: float | None = None
    reasons: list[str] = Field(default_factory=list)


class RefineItemResult(StrictModel):
    id: str
    refined_text: str
    segments: list[SegmentResult] = Field(default_factory=list)
    raw_span: tuple[int, int] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Usage(StrictModel):
    words_in: int = 0
    words_out: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    units_billed: float = 0.0
    cost: float = 0.0
    currency: str = "USD"
    latency_ms: float = 0.0


class UsageEstimate(StrictModel):
    words: int = 0
    tokens: int = 0
    units: float = 0.0
    cost: float = 0.0
    currency: str = "USD"
    unknown: bool = False
    basis: str = ""


class IntegrityReport(StrictModel):
    expected: int = 0
    recovered: int = 0
    missing: list[str] = Field(default_factory=list)
    duplicated: list[str] = Field(default_factory=list)
    unexpected: list[str] = Field(default_factory=list)
    order_ok: bool = True
    checksum_ok: bool = True
    strategy: str = "structural"
    notes: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (
            self.expected == self.recovered
            and not self.missing
            and not self.duplicated
            and not self.unexpected
        )


class RefineResponse(StrictModel):
    batch_id: str
    provider_id: str
    request_id: str
    items: list[RefineItemResult] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    raw: str = ""
    integrity: IntegrityReport = Field(default_factory=IntegrityReport)


# --------------------------------------------------------------------------------------
# Work units
# --------------------------------------------------------------------------------------


class BatchItem(StrictModel):
    id: str
    batch_id: str
    passage_id: str | None = None
    segment_ids: list[str] = Field(default_factory=list)
    words: int = 0
    escaped_delimiters: int = 0
    order: int = 0


class Batch(StrictModel):
    id: str
    job_id: str
    provider_id: str
    account_id: str
    state: BatchState = BatchState.PLANNED
    items: list[BatchItem] = Field(default_factory=list)
    words: int = 0
    attempts: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    request_id: str | None = None


class Job(StrictModel):
    id: str
    doc_id: str
    provider_id: str
    account_id: str
    state: JobState = JobState.CREATED
    revision: int = 1
    options: dict[str, Any] = Field(default_factory=dict)
    error: dict[str, Any] | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# --------------------------------------------------------------------------------------
# Post-editing
# --------------------------------------------------------------------------------------


class MicroEdit(StrictModel):
    id: str
    segment_id: str
    op: EditOp
    span: tuple[int, int]
    before: str
    after: str
    reason_code: ReasonCode
    justification: str = Field(max_length=240)
    risk: Literal["low", "medium", "high"] = "low"

    @field_validator("after")
    @classmethod
    def _differs(cls, v: str, info: Any) -> str:
        before = info.data.get("before")
        if before is not None and v == before:
            raise ValueError("edit must change the text")
        return v


class GuardrailReport(StrictModel):
    accepted: list[str] = Field(default_factory=list)
    rejected: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    would_be_rewrite: bool = False

    @property
    def clean(self) -> bool:
        return not self.rejected and not self.would_be_rewrite


class DiffHunk(StrictModel):
    kind: Literal["equal", "insert", "delete", "replace"]
    before: str = ""
    after: str = ""
    edit_id: str | None = None


class ApprovalPayload(StrictModel):
    """Exactly what a human is shown before approving (SPEC-00 §9)."""

    passage_id: str
    original: str
    refined: str
    edited: str
    hunks: list[DiffHunk] = Field(default_factory=list)
    edits: list[MicroEdit] = Field(default_factory=list)
    guardrail_report: GuardrailReport = Field(default_factory=GuardrailReport)
    state: ApprovalState = ApprovalState.PROPOSED
    revision: int = 1
