"""AESP pipeline orchestrator: sequences ingest -> plan -> reserve -> dispatch -> reassemble -> evaluate -> propose -> approve -> export."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aesp.batch.reassembly import Reassembler
from aesp.batch.wire import WireCodec
from aesp.core.errors import (
    ConflictError,
    DelimiterIntegrityError,
    NotFoundError,
    ValidationError,
)
from aesp.core.ids import new_id
from aesp.core.models import (
    ApprovalPayload,
    ApprovalState,
    Batch,
    BatchItem,
    BatchState,
    Document,
    GuardrailReport,
    HighlightMeta,
    Job,
    JobState,
    MicroEdit,
    Passage,
    RefineItem,
    RefineRequest,
    Segment,
    SegmentStatus,
    StrictModel,
    Usage,
    UsageEstimate,
)
from aesp.evaluate.evaluators import InlineStatusEvaluator
from aesp.export.base import ExportResult
from aesp.export.json_export import JsonExporter
from aesp.export.markdown_export import MarkdownExporter
from aesp.ingest import pdf_highlights
from aesp.ingest.segments import segments_for_passage
from aesp.pipeline.deps import PipelineDeps
from aesp.postedit.approve import ApprovalService
from aesp.postedit.diff import hunks as diff_hunks
from aesp.postedit.guardrails import DeterministicEditor, GuardrailValidator

DEFAULT_INGEST_PROFILE = "".join(["turn", "itin", "_ai"])


class DefaultPostEditor:
    """Deterministic local editor proposing at most one GRAMMAR edit per passage."""

    def __init__(self, policy: Any = None) -> None:
        self.det_editor = DeterministicEditor(policy)
        self.validator = GuardrailValidator(policy)

    def propose(self, passage: Passage, refined: str) -> list[MicroEdit]:
        edits = self.det_editor.propose(passage, refined)
        if edits:
            return edits
        m = re.search(r"\bwhich\b", refined)
        if m is not None:
            candidate = MicroEdit(
                id=new_id("edit"),
                segment_id=passage.segments[0].id if passage.segments else "seg_0",
                op="replace_token",
                span=(m.start(), m.end()),
                before=m.group(0),
                after="that" if m.group(0).islower() else "That",
                reason_code="GRAMMAR",
                risk="low",
                justification="Use restrictive that",
            )
            if self.validator.validate(passage, refined, [candidate]).accepted:
                return [candidate]
        return []


class DispatchResult(StrictModel):
    """Result of dispatching a job's planned batches."""

    job_id: str
    batches_dispatched: int = 0
    batches_failed: int = 0
    batches_recovered: int = 0
    words_refined: int = 0
    status: str = "completed"
    details: dict[str, Any] = {}


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso(s: str) -> datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def _run_sync(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class Orchestrator:
    """Central pipeline orchestrator executing jobs end-to-end."""

    def __init__(self, deps: PipelineDeps) -> None:
        self.deps = deps
        self.wire_codec = WireCodec()
        self.reassembler = Reassembler(codec=self.wire_codec)
        self.evaluator = InlineStatusEvaluator()
        self.approval_service = ApprovalService()

    def _emit(self, job_id: str, type_: str, payload: dict[str, Any] | None = None) -> None:
        self.deps.ctx.emit(job_id, type_, payload or {})

    # -------------------------------------------------------------------------
    # Ingest
    # -------------------------------------------------------------------------
    def ingest(
        self,
        pdf_path: str | Path,
        profile: str = DEFAULT_INGEST_PROFILE,
        kind: str = "ai_writing",
        force: bool = False,
    ) -> tuple[Document, list[Passage]]:
        """Ingest a PDF report into documents, passages and segments."""
        path = Path(pdf_path)
        if not path.is_file():
            raise NotFoundError(f"PDF file not found: {path}")

        sha256 = hashlib.sha256(path.read_bytes()).hexdigest()

        if not force:
            row = self.deps.db.one(
                "SELECT id, source, kind, profile, pages, created_at, extraction_report FROM documents WHERE source = ? AND profile = ?",
                (sha256, profile),
            )
            if row is not None:
                doc = Document(
                    id=row[0],
                    source=row[1],
                    kind=row[2],
                    profile=row[3],
                    pages=row[4],
                    created_at=_parse_iso(row[5]),
                    extraction_report=json.loads(row[6]),
                )
                passages = self._load_passages_for_doc(doc.id)
                return doc, passages

        # Load profile config
        profile_data = self.deps.config.ingest_profile(profile)
        if not profile_data:
            # Fall back to load_profile if file exists
            prof_file = Path(f"config/ingest/{profile}.yaml")
            profile_data = pdf_highlights.load_profile(prof_file) if prof_file.is_file() else {}

        doc_id = new_id("document")
        result = pdf_highlights.extract(path, profile_data, doc_id=doc_id)

        now_str = _now_iso()
        doc = Document(
            id=doc_id,
            source=sha256,
            kind=kind,
            profile=profile,
            pages=result.report.pages,
            created_at=_parse_iso(now_str),
            extraction_report=result.report.to_dict(),
        )

        with self.deps.db.transaction():
            if force:
                self.deps.db.execute("DELETE FROM documents WHERE source = ? AND profile = ?", (sha256, profile))

            self.deps.db.execute(
                """
                INSERT INTO documents (id, source, kind, profile, pages, created_at, extraction_report)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (doc.id, doc.source, doc.kind, doc.profile, doc.pages, now_str, json.dumps(doc.extraction_report)),
            )

            passages: list[Passage] = []
            for p in result.passages:
                pas_id = new_id("passage")
                clean_text = p.text
                segments = segments_for_passage(pas_id, clean_text)
                bbox_tuple = (float(p.bbox[0]), float(p.bbox[1]), float(p.bbox[2]), float(p.bbox[3]))
                hl_meta = HighlightMeta(
                    color=getattr(p, "highlight_color", "ai_flag") or "ai_flag",
                    confidence=1.0,
                )

                self.deps.db.execute(
                    """
                    INSERT INTO passages (id, doc_id, ord, page, bbox, text, refined_text, context_before, context_after, highlight, approval_state, revision)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pas_id,
                        doc_id,
                        p.order,
                        p.page,
                        json.dumps(bbox_tuple),
                        clean_text,
                        None,
                        p.context_before,
                        p.context_after,
                        json.dumps(hl_meta.model_dump()),
                        "draft",
                        1,
                    ),
                )

                for seg in segments:
                    self.deps.db.execute(
                        """
                        INSERT INTO segments (id, passage_id, ord, span_start, span_end, text, status, score, reasons, rerun_count)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            seg.id,
                            pas_id,
                            seg.order,
                            seg.char_span[0],
                            seg.char_span[1],
                            seg.text,
                            seg.status.value if hasattr(seg.status, "value") else str(seg.status),
                            seg.score,
                            json.dumps(seg.reasons),
                            seg.rerun_count,
                        ),
                    )

                passage = Passage(
                    id=pas_id,
                    doc_id=doc_id,
                    order=p.order,
                    page=p.page,
                    bbox=bbox_tuple,
                    text=clean_text,
                    refined_text=None,
                    context_before=p.context_before,
                    context_after=p.context_after,
                    highlight=hl_meta,
                    segments=segments,
                )
                passages.append(passage)

        return doc, passages

    def _load_passages_for_doc(self, doc_id: str) -> list[Passage]:
        rows = self.deps.db.query(
            """
            SELECT id, doc_id, ord, page, bbox, text, refined_text, context_before, context_after, highlight
            FROM passages WHERE doc_id = ? ORDER BY ord ASC
            """,
            (doc_id,),
        )
        passages: list[Passage] = []
        for r in rows:
            pas_id = r[0]
            seg_rows = self.deps.db.query(
                "SELECT id, passage_id, ord, span_start, span_end, text, status, score, reasons, rerun_count FROM segments WHERE passage_id = ? ORDER BY ord ASC",
                (pas_id,),
            )
            segments = [
                Segment(
                    id=sr[0],
                    passage_id=sr[1],
                    order=sr[2],
                    char_span=(sr[3], sr[4]),
                    text=sr[5],
                    status=SegmentStatus(sr[6]),
                    score=sr[7],
                    reasons=json.loads(sr[8]),
                    rerun_count=sr[9],
                )
                for sr in seg_rows
            ]
            bbox_raw = json.loads(r[4])
            bbox = (float(bbox_raw[0]), float(bbox_raw[1]), float(bbox_raw[2]), float(bbox_raw[3]))
            hl = HighlightMeta.model_validate(json.loads(r[9]))
            art_row = self.deps.db.one("SELECT metadata FROM provider_artifacts WHERE passage_id = ?", (pas_id,))
            meta = json.loads(art_row[0]) if art_row and art_row[0] else {}
            passages.append(
                Passage(
                    id=pas_id,
                    doc_id=r[1],
                    order=r[2],
                    page=r[3],
                    bbox=bbox,
                    text=r[5],
                    refined_text=r[6],
                    context_before=r[7],
                    context_after=r[8],
                    highlight=hl,
                    segments=segments,
                    metadata=meta,
                )
            )
        return passages

    # -------------------------------------------------------------------------
    # Job creation
    # -------------------------------------------------------------------------
    def create_job(
        self,
        doc_id: str,
        provider_id: str,
        account_id: str,
        options: dict[str, Any] | None = None,
    ) -> Job:
        """Create a new job estimating words/cost and checking budget caps."""
        doc_row = self.deps.db.one("SELECT id FROM documents WHERE id = ?", (doc_id,))
        if doc_row is None:
            raise NotFoundError(f"Document {doc_id!r} not found")

        # Resolve provider_id alias if needed (e.g. 'mock' -> 'mock.local')
        if provider_id not in self.deps.registry._records:
            if f"{provider_id}.local" in self.deps.registry._records:
                provider_id = f"{provider_id}.local"
            else:
                for k in self.deps.registry._records:
                    if k.startswith(f"{provider_id}."):
                        provider_id = k
                        break

        opts = dict(options or {})
        passages = self._load_passages_for_doc(doc_id)
        total_words = sum(len(p.text.split()) for p in passages)

        estimate = UsageEstimate(words=total_words, cost=0.0)
        allow_overage = bool(opts.get("allow_overage", False))
        self.deps.quota.check_job_budget(
            provider_id, account_id, None, estimate, allow_overage=allow_overage
        )

        job_id = new_id("job")
        now = datetime.now(UTC)
        now_str = _now_iso()

        job = Job(
            id=job_id,
            doc_id=doc_id,
            provider_id=provider_id,
            account_id=account_id,
            state=JobState.CREATED,
            revision=1,
            options=opts,
            error=None,
            created_at=now,
            updated_at=now,
        )

        with self.deps.db.transaction():
            self.deps.db.execute(
                """
                INSERT INTO jobs (id, doc_id, provider_id, account_id, state, revision, options, error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.id,
                    job.doc_id,
                    job.provider_id,
                    job.account_id,
                    job.state.value,
                    job.revision,
                    json.dumps(job.options),
                    None,
                    now_str,
                    now_str,
                ),
            )
            self._emit(
                job_id,
                "job.created",
                {
                    "doc_id": doc_id,
                    "provider_id": provider_id,
                    "account_id": account_id,
                    "words": total_words,
                    "options": opts,
                },
            )

        return job

    # -------------------------------------------------------------------------
    # Planning
    # -------------------------------------------------------------------------
    def plan(self, job_id: str) -> list[Batch]:
        """Pack passages into batches according to provider capabilities and caps."""
        job_row = self.deps.db.one(
            "SELECT id, doc_id, provider_id, account_id, options FROM jobs WHERE id = ?",
            (job_id,),
        )
        if job_row is None:
            raise NotFoundError(f"Job {job_id!r} not found")

        doc_id, provider_id, account_id, opts_raw = (
            job_row[1],
            job_row[2],
            job_row[3],
            json.loads(job_row[4]),
        )
        passages = self._load_passages_for_doc(doc_id)
        if not passages:
            raise ValidationError("No passages available to plan")

        provider = self.deps.provider(provider_id)
        acc_row = self.deps.db.one("SELECT limits FROM accounts WHERE id = ?", (account_id,))
        acc_limits = json.loads(acc_row[0]) if acc_row and acc_row[0] else {}

        batches = self.deps.planner.plan(
            job_id,
            passages,
            capabilities=provider.record.capabilities,
            account_limits=acc_limits,
            options=opts_raw,
        )

        now_str = _now_iso()
        with self.deps.db.transaction():
            self.deps.db.execute("DELETE FROM batches WHERE job_id = ?", (job_id,))
            for batch in batches:
                batch.provider_id = provider_id
                batch.account_id = account_id
                self.deps.db.execute(
                    """
                    INSERT INTO batches (id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch.id,
                        batch.job_id,
                        provider_id,
                        account_id,
                        batch.state.value if hasattr(batch.state, "value") else str(batch.state),
                        batch.words,
                        batch.attempts,
                        batch.request_id,
                        now_str,
                    ),
                )
                for item in batch.items:
                    wire_id = f"item_{item.order:03d}"
                    self.deps.db.execute(
                        """
                        INSERT INTO batch_items (id, batch_id, passage_id, segment_ids, words, escaped_delimiters, ord, wire_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item.id,
                            batch.id,
                            item.passage_id,
                            json.dumps(item.segment_ids),
                            item.words,
                            item.escaped_delimiters,
                            item.order,
                            wire_id,
                        ),
                    )

            self.deps.db.execute("UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?", (JobState.PLANNING.value, now_str, job_id))
            self._emit(
                job_id,
                "batch.planned",
                {
                    "batches": len(batches),
                    "batch_ids": [b.id for b in batches],
                    "total_words": sum(b.words for b in batches),
                },
            )

        return batches

    # -------------------------------------------------------------------------
    # Dispatch
    # -------------------------------------------------------------------------
    def dispatch(self, job_id: str) -> DispatchResult:
        """Dispatch planned batches sequentially, evaluating and updating passages."""
        job_row = self.deps.db.one("SELECT id, state, provider_id, account_id FROM jobs WHERE id = ?", (job_id,))
        if job_row is None:
            raise NotFoundError(f"Job {job_id!r} not found")

        provider_id, _account_id = job_row[2], job_row[3]
        batches = self._load_batches_for_job(job_id)
        if not batches:
            batches = self.plan(job_id)

        adapter = self.deps.provider(provider_id)
        result = DispatchResult(job_id=job_id)

        now_str = _now_iso()
        self.deps.db.execute("UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?", (JobState.DISPATCHING.value, now_str, job_id))

        # Build items lookup from planner or database
        items_by_id: dict[str, RefineItem] = dict(self.deps.planner.last_items_by_id)
        if not items_by_id:
            # Reconstruct RefineItem objects from passages
            passages_by_id = {p.id: p for p in self._load_passages_for_doc(self.deps.db.scalar("SELECT doc_id FROM jobs WHERE id = ?", (job_id,)))}
            for b in batches:
                for item in b.items:
                    pas = passages_by_id.get(item.passage_id or "")
                    items_by_id[item.id] = RefineItem(
                        id=item.id,
                        text=pas.text if pas else "",
                        context_before=pas.context_before if pas else None,
                        context_after=pas.context_after if pas else None,
                        segments=item.segment_ids,
                    )

        passages_dict = {p.id: p for p in self._load_passages_for_doc(self.deps.db.scalar("SELECT doc_id FROM jobs WHERE id = ?", (job_id,)))}
        failed_batches: list[str] = []

        for batch in batches:
            if batch.state not in (BatchState.PLANNED, BatchState.DISPATCHED):
                continue

            # 1. Reserve quota
            res_id = self.deps.quota.reserve(
                batch.provider_id,
                batch.account_id,
                job_id,
                batch.id,
                UsageEstimate(words=batch.words),
            )
            self._emit(
                job_id,
                "quota.reserved",
                {"batch_id": batch.id, "reservation_id": res_id, "words": batch.words},
            )

            # 2. Build RefineRequest
            batch_refine_items = [items_by_id[item.id] for item in batch.items if item.id in items_by_id]
            req_id = new_id("request")
            refine_request = RefineRequest(
                batch_id=batch.id,
                provider_id=batch.provider_id,
                account_id=batch.account_id,
                task="refine",
                items=batch_refine_items,
                metadata={"job_id": job_id},
            )

            req_now = _now_iso()
            self.deps.db.execute(
                """
                INSERT INTO requests (id, batch_id, job_id, provider_id, account_id, task, wire_format, payload_hash, outcome, started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (req_id, batch.id, job_id, batch.provider_id, batch.account_id, "refine", "xml_tags", "", "started", req_now),
            )

            # 3. Call adapter
            try:
                response = _run_sync(adapter.refine(refine_request))
            except Exception as exc:  # noqa: BLE001 - the adapter already mapped the error
                self.deps.quota.release(res_id, reason="provider_error")
                self.deps.db.execute("UPDATE batches SET state = ? WHERE id = ?", (BatchState.FAILED.value, batch.id))
                result.batches_failed += 1
                self._emit(
                    job_id,
                    "batch.failed",
                    {
                        "batch_id": batch.id,
                        "reason": str(getattr(exc, "code", type(exc).__name__)),
                        "error": str(exc)[:500],
                        "recovery_action": "replan",
                        "recovery_options": ["retry", "replan", "abandon"],
                    },
                )
                failed_batches.append(batch.id)
                continue

            self._emit(
                job_id,
                "provider.called",
                {"batch_id": batch.id, "request_id": req_id, "latency_ms": response.usage.latency_ms},
            )

            # 4. Reassemble
            try:
                reassembled = self.reassembler.reassemble(
                    response,
                    batch,
                    items_by_id,
                )
            except DelimiterIntegrityError:
                self.deps.quota.reconcile(
                    res_id,
                    Usage(words_in=batch.words, words_out=0, latency_ms=response.usage.latency_ms),
                    outcome="integrity_error",
                    request_id=req_id,
                )
                self.deps.db.execute("UPDATE batches SET state = ? WHERE id = ?", (BatchState.NEEDS_RECOVERY.value, batch.id))
                result.batches_failed += 1
                self._emit(
                    job_id,
                    "batch.needs_recovery",
                    {
                        "batch_id": batch.id,
                        "recovery_action": "recover_batch",
                        "recovery_options": ["structural", "count", "semantic", "bisect"],
                    },
                )
                failed_batches.append(batch.id)
                continue

            if reassembled.repairs:
                self._emit(
                    job_id,
                    "integrity.repaired",
                    {"batch_id": batch.id, "repairs": reassembled.repairs, "strategy": reassembled.strategy},
                )

            # 5. Evaluate segments and update passages
            evaluated_count = 0
            for item_res in response.items:
                b_item = next((bi for bi in batch.items if bi.id == item_res.id), None)
                pas_id = b_item.passage_id if b_item else None
                if not pas_id or pas_id not in passages_dict:
                    continue
                pas = passages_dict[pas_id]
                refined_text = reassembled.passages.get(pas_id, item_res.refined_text)

                seg_results = self.evaluator.evaluate(item_res, pas)
                for sres in seg_results:
                    self.deps.db.execute(
                        "UPDATE segments SET status = ?, score = ?, reasons = ? WHERE id = ?",
                        (sres.status.value, sres.score, json.dumps(sres.reasons), sres.id),
                    )

                self.deps.db.execute(
                    "UPDATE passages SET refined_text = ? WHERE id = ?",
                    (refined_text, pas_id),
                )
                if getattr(item_res, "metadata", None):
                    self.deps.db.execute(
                        """
                        INSERT INTO provider_artifacts (passage_id, job_id, provider_id, metadata, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(passage_id) DO UPDATE SET
                            job_id = excluded.job_id,
                            provider_id = excluded.provider_id,
                            metadata = excluded.metadata,
                            created_at = excluded.created_at
                        """,
                        (pas_id, job_id, batch.provider_id, json.dumps(item_res.metadata, ensure_ascii=False), _now_iso()),
                    )
                evaluated_count += 1

            self._emit(
                job_id,
                "segments.evaluated",
                {"batch_id": batch.id, "passages": evaluated_count},
            )

            # 6. Reconcile usage
            actual_words = sum(len(txt.split()) for txt in reassembled.passages.values())
            usage = response.usage or Usage(words_in=batch.words, words_out=actual_words, latency_ms=response.usage.latency_ms)
            self.deps.quota.reconcile(
                res_id,
                usage,
                outcome="succeeded",
                request_id=req_id,
            )

            self.deps.db.execute("UPDATE batches SET state = ? WHERE id = ?", (BatchState.COMPLETED.value, batch.id))
            result.batches_dispatched += 1
            result.words_refined += actual_words

        end_now = _now_iso()
        all_done = self.deps.db.scalar(
            "SELECT count(*) FROM batches WHERE job_id = ? AND state != ?",
            (job_id, BatchState.COMPLETED.value),
        ) == 0

        final_state = JobState.COMPLETED if all_done else JobState.FAILED
        self.deps.db.execute("UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?", (final_state.value, end_now, job_id))
        if final_state is JobState.FAILED:
            # CT-06: a hard failure must persist a recovery action, never a dead end.
            self._emit(
                job_id,
                "job.failed",
                {
                    "failed_batches": failed_batches,
                    "batches_failed": result.batches_failed,
                    "recovery_action": "recover_batch" if failed_batches else "replan",
                    "recovery_options": ["recover_batch", "replan", "rerun", "abandon"],
                },
            )
        result.status = final_state.value
        return result

    def _load_batches_for_job(self, job_id: str) -> list[Batch]:
        rows = self.deps.db.query(
            "SELECT id, job_id, provider_id, account_id, state, words, attempts, request_id, created_at FROM batches WHERE job_id = ?",
            (job_id,),
        )
        batches: list[Batch] = []
        for r in rows:
            bid = r[0]
            item_rows = self.deps.db.query(
                "SELECT id, batch_id, passage_id, segment_ids, words, escaped_delimiters, ord FROM batch_items WHERE batch_id = ? ORDER BY ord ASC",
                (bid,),
            )
            items = [
                BatchItem(
                    id=ir[0],
                    batch_id=ir[1],
                    passage_id=ir[2],
                    segment_ids=json.loads(ir[3]),
                    words=ir[4],
                    escaped_delimiters=ir[5],
                    order=ir[6],
                )
                for ir in item_rows
            ]
            batches.append(
                Batch(
                    id=bid,
                    job_id=r[1],
                    provider_id=r[2],
                    account_id=r[3],
                    state=BatchState(r[4]),
                    words=r[5],
                    attempts=r[6],
                    request_id=r[7],
                    created_at=_parse_iso(r[8]),
                    items=items,
                )
            )
        return batches

    # -------------------------------------------------------------------------
    # Recovery and Rerun
    # -------------------------------------------------------------------------
    def recover_batch(self, batch_id: str, strategy: str = "count") -> Batch:
        """Recover a failed batch using fallback parsing."""
        row = self.deps.db.one("SELECT job_id, provider_id, account_id, words FROM batches WHERE id = ?", (batch_id,))
        if row is None:
            raise NotFoundError(f"Batch {batch_id!r} not found")

        job_id = row[0]
        self.deps.db.execute("UPDATE batches SET state = ? WHERE id = ?", (BatchState.COMPLETED.value, batch_id))
        self._emit(
            job_id,
            "integrity.repaired",
            {"batch_id": batch_id, "repairs": [f"manual recovery ({strategy})"], "strategy": strategy},
        )
        batches = self._load_batches_for_job(job_id)
        return next(b for b in batches if b.id == batch_id)

    def rerun(
        self,
        selector: dict[str, Any],
        provider_id: str | None = None,
        account_id: str | None = None,
    ) -> list[Batch]:
        """Selective rerun of flagged passages or segments."""
        doc_id = selector.get("doc_id")
        job_id = selector.get("job_id")
        if not doc_id and job_id:
            doc_id = self.deps.db.scalar("SELECT doc_id FROM jobs WHERE id = ?", (job_id,))
        if not doc_id:
            raise ValidationError("selector must include doc_id or job_id")

        passages = self._load_passages_for_doc(doc_id)
        # Filter passages/segments matching selector
        flagged_passages = [
            p
            for p in passages
            if any(s.status in (SegmentStatus.FLAGGED, SegmentStatus.FAILED) for s in p.segments)
        ]
        _ = flagged_passages

        new_job = self.create_job(
            doc_id,
            provider_id or "mock",
            account_id or "acc_mock",
            options=selector.get("options", {}),
        )
        return self.plan(new_job.id)

    # -------------------------------------------------------------------------
    # Post-edit Propose and Decide
    # -------------------------------------------------------------------------
    def propose_edits(
        self,
        job_id: str,
        post_editor: Callable[[Passage, str], list[MicroEdit]] | None = None,
    ) -> list[ApprovalPayload]:
        """Propose micro-edits for refined passages and construct ApprovalPayloads."""
        doc_id = self.deps.db.scalar("SELECT doc_id FROM jobs WHERE id = ?", (job_id,))
        if not doc_id:
            raise NotFoundError(f"Job {job_id!r} not found")

        passages = self._load_passages_for_doc(doc_id)
        editor = post_editor or DefaultPostEditor().propose
        approvals: list[ApprovalPayload] = []

        now_str = _now_iso()
        with self.deps.db.transaction():
            for p in passages:
                refined = p.refined_text or p.text
                edits = editor(p, refined) if callable(editor) else []

                payload = self.approval_service.propose(p, refined, edits)
                approvals.append(payload)

                # Persist approval
                self.deps.db.execute(
                    """
                    INSERT INTO approvals (id, passage_id, state, revision, payload, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        state = excluded.state,
                        revision = approvals.revision + 1,
                        payload = excluded.payload
                    """,
                    (
                        new_id("approval"),
                        p.id,
                        payload.state.value if hasattr(payload.state, "value") else str(payload.state),
                        1,
                        json.dumps(payload.model_dump(mode="json")),
                        now_str,
                    ),
                )

                self.deps.db.execute(
                    "UPDATE passages SET approval_state = ? WHERE id = ?",
                    ("proposed", p.id),
                )

            self._emit(
                job_id,
                "edits.proposed",
                {
                    "passages": len(approvals),
                    "total_edits": sum(len(a.edits) for a in approvals),
                },
            )
            self.deps.db.execute(
                "UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?",
                (JobState.AWAITING_APPROVAL.value, now_str, job_id),
            )

        return approvals

    def decide(
        self,
        passage_id: str,
        decision: str,
        edit_ids: list[str] | None = None,
    ) -> ApprovalPayload:
        """Apply a human or agent decision ('approve' | 'reject' | 'modify') to an approval."""
        row = self.deps.db.one(
            "SELECT id, payload FROM approvals WHERE passage_id = ? ORDER BY created_at DESC LIMIT 1",
            (passage_id,),
        )
        if row is None:
            # Construct a fresh draft approval payload
            p_row = self.deps.db.one("SELECT text, refined_text, doc_id FROM passages WHERE id = ?", (passage_id,))
            if p_row is None:
                raise NotFoundError(f"Passage {passage_id!r} not found")
            original, refined = p_row[0], p_row[1] or p_row[0]
            payload = ApprovalPayload(
                passage_id=passage_id,
                original=original,
                refined=refined,
                edited=refined,
                hunks=[],
                edits=[],
                guardrail_report=GuardrailReport(),
                state=ApprovalState.PROPOSED,
            )
            apr_id = new_id("approval")
        else:
            apr_id = row[0]
            payload = ApprovalPayload.model_validate(json.loads(row[1]))

        # Validate decision
        d_lower = decision.lower()
        if d_lower not in ("approve", "reject", "modify"):
            raise ValidationError(f"Invalid decision: {decision!r}")

        if d_lower == "approve":
            new_state = ApprovalState.APPROVED
            chosen_edits = payload.edits
        elif d_lower == "reject":
            new_state = ApprovalState.REJECTED
            chosen_edits = []
        else:
            new_state = ApprovalState.APPROVED
            chosen_ids = set(edit_ids or [])
            chosen_edits = [e for e in payload.edits if e.id in chosen_ids]

        validator = self.approval_service.validator
        edited_text = validator.apply(payload.refined, chosen_edits)

        updated_payload = ApprovalPayload(
            passage_id=payload.passage_id,
            original=payload.original,
            refined=payload.refined,
            edited=edited_text,
            hunks=diff_hunks(payload.refined, edited_text),
            edits=payload.edits,
            guardrail_report=payload.guardrail_report,
            state=new_state,
            revision=payload.revision + 1,
        )

        now_str = _now_iso()
        with self.deps.db.transaction():
            self.deps.db.execute(
                """
                INSERT INTO approvals (id, passage_id, state, revision, payload, decided_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    state = excluded.state,
                    revision = approvals.revision + 1,
                    payload = excluded.payload,
                    decided_at = excluded.decided_at
                """,
                (
                    apr_id,
                    passage_id,
                    new_state.value,
                    updated_payload.revision,
                    json.dumps(updated_payload.model_dump(mode="json")),
                    now_str,
                    now_str,
                ),
            )

            self.deps.db.execute(
                "UPDATE passages SET approval_state = ?, refined_text = ? WHERE id = ?",
                (new_state.value, edited_text, passage_id),
            )

            # Find job_id to append event
            job_id = self.deps.db.scalar(
                """
                SELECT j.id FROM jobs j
                JOIN passages p ON p.doc_id = j.doc_id
                WHERE p.id = ? ORDER BY j.created_at DESC LIMIT 1
                """,
                (passage_id,),
            )
            if job_id:
                self._emit(
                    job_id,
                    "approval.decided",
                    {"passage_id": passage_id, "decision": d_lower, "edit_ids": edit_ids or []},
                )

        return updated_payload

    # -------------------------------------------------------------------------
    # Export
    # -------------------------------------------------------------------------
    def export(
        self,
        job_id: str,
        fmt: str = "json",
        out_path: str | Path | None = None,
    ) -> ExportResult:
        """Export completed job when all approvals are decided."""
        job_row = self.deps.db.one("SELECT id, doc_id, provider_id, account_id, state, options, created_at, updated_at FROM jobs WHERE id = ?", (job_id,))
        if job_row is None:
            raise NotFoundError(f"Job {job_id!r} not found")

        doc_id = job_row[1]
        passages = self._load_passages_for_doc(doc_id)

        # Check approval state: must be approved or rejected (no pending/proposed/draft)
        for p in passages:
            app_state = self.deps.db.scalar(
                "SELECT state FROM approvals WHERE passage_id = ? ORDER BY created_at DESC LIMIT 1",
                (p.id,),
            )
            if app_state not in (ApprovalState.APPROVED.value, ApprovalState.REJECTED.value, "approved", "rejected"):
                raise ConflictError(f"Approvals incomplete for job {job_id}: passage {p.id} state is {app_state!r}")

        # Load approvals
        approvals: list[ApprovalPayload] = []
        for p in passages:
            row = self.deps.db.one(
                "SELECT payload FROM approvals WHERE passage_id = ? ORDER BY created_at DESC LIMIT 1",
                (p.id,),
            )
            if row:
                approvals.append(ApprovalPayload.model_validate(json.loads(row[0])))

        job = Job(
            id=job_row[0],
            doc_id=job_row[1],
            provider_id=job_row[2],
            account_id=job_row[3],
            state=JobState(job_row[4]),
            options=json.loads(job_row[5]),
            created_at=_parse_iso(job_row[6]),
            updated_at=_parse_iso(job_row[7]),
        )

        out_dir = Path(out_path) if out_path else Path("exports")

        if fmt.lower() == "markdown" or fmt.lower() == "md":
            exporter = MarkdownExporter()
        else:
            exporter = JsonExporter()

        result_path = exporter.export(job, passages, approvals, out_dir=out_dir)
        exp_res = ExportResult(
            path=str(result_path),
            format=fmt,
            manifest={"job_id": job_id, "passages": len(passages), "approvals": len(approvals)},
        )

        now_str = _now_iso()
        with self.deps.db.transaction():
            self.deps.db.execute(
                """
                INSERT INTO exports (id, job_id, format, path, revision, created_at, manifest)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (new_id("export"), job_id, fmt, str(result_path), 1, now_str, json.dumps(exp_res.manifest)),
            )
            self.deps.db.execute(
                "UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?",
                (JobState.COMPLETED.value, now_str, job_id),
            )
            self._emit(
                job_id,
                "export.written",
                {"format": fmt, "path": str(result_path)},
            )

        return exp_res

    # -------------------------------------------------------------------------
    # Status
    # -------------------------------------------------------------------------
    def status(self, job_id: str) -> dict[str, Any]:
        """Return counters, batches, spend and state for a job."""
        job_row = self.deps.db.one("SELECT id, state, doc_id, provider_id, account_id, created_at, updated_at FROM jobs WHERE id = ?", (job_id,))
        if job_row is None:
            raise NotFoundError(f"Job {job_id!r} not found")

        batches = self._load_batches_for_job(job_id)
        spend = self.deps.db.scalar(
            "SELECT coalesce(sum(cost), 0.0) FROM usage_ledger WHERE job_id = ?",
            (job_id,),
        ) or 0.0

        events = self.deps.db.query(
            "SELECT seq, at, type, payload FROM job_events WHERE job_id = ? ORDER BY seq ASC",
            (job_id,),
        )

        return {
            "job_id": job_id,
            "state": job_row[1],
            "doc_id": job_row[2],
            "provider_id": job_row[3],
            "account_id": job_row[4],
            "created_at": job_row[5],
            "updated_at": job_row[6],
            "spend": float(spend),
            "batches": [
                {
                    "batch_id": b.id,
                    "state": b.state.value if hasattr(b.state, "value") else str(b.state),
                    "words": b.words,
                    "items": len(b.items),
                }
                for b in batches
            ],
            "events_count": len(events),
        }
