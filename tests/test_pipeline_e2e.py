"""End-to-end pipeline tests (SPEC-00 CT-06, §5, §6, §9, §10)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.errors import ConflictError
from aesp.core.models import (
    ApprovalState,
    JobState,
    SegmentStatus,
)
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator

FIXTURE_PDF = Path(__file__).resolve().parents[1] / "fixtures" / "paper_a_v5_humanized_opus.pdf"


@pytest.fixture
def test_deps(tmp_path: Path) -> PipelineDeps:
    db = Database.open(tmp_path / "test.db")
    config = ConfigStore.load("config")
    ctx = Context(db=db, config=config)
    return PipelineDeps.from_context(ctx)


def test_pipeline_e2e_full_lifecycle(test_deps: PipelineDeps, tmp_path: Path) -> None:
    orch = Orchestrator(test_deps)

    # 1. Ingest fixture PDF
    doc, passages = orch.ingest(FIXTURE_PDF, force=True)
    assert len(passages) == 24, "Expected exactly 24 passages from checked-in fixture"
    assert doc.pages == 16

    # 2. Create job
    job = orch.create_job(doc.id, provider_id="mock", account_id="acc_mock")
    assert job.id.startswith("job_")
    assert job.state == JobState.CREATED

    # 3. Plan batches
    batches = orch.plan(job.id)
    assert len(batches) >= 1
    # Check that batches respect mock cap (3000 words max)
    provider = test_deps.provider("mock")
    max_words = provider.record.capabilities.max_words_per_request
    for b in batches:
        assert b.words <= max_words, f"Batch {b.id} word count {b.words} exceeds cap {max_words}"

    # 4. Dispatch batches
    disp_res = orch.dispatch(job.id)
    assert disp_res.status == "completed"
    assert disp_res.batches_dispatched == len(batches)
    assert disp_res.words_refined > 0

    # Every passage must have refined text
    refined_passages = orch._load_passages_for_doc(doc.id)
    for p in refined_passages:
        assert p.refined_text is not None and len(p.refined_text.strip()) > 0
        # Segments must carry valid evaluated statuses
        assert len(p.segments) > 0
        for seg in p.segments:
            assert seg.status in (
                SegmentStatus.PASSED,
                SegmentStatus.FLAGGED,
                SegmentStatus.REFINED,
                SegmentStatus.PENDING,
                SegmentStatus.FAILED,
                SegmentStatus.SKIPPED,
            )

    # 5. Propose micro-edits
    approvals = orch.propose_edits(job.id)
    assert len(approvals) == 24
    # At least one ApprovalPayload must have hunks
    assert any(len(a.hunks) > 0 for a in approvals)
    # At least one ApprovalPayload must have proposed edits from local editor
    assert any(len(a.edits) > 0 for a in approvals)

    # 6. Export MUST refuse before approvals are decided
    with pytest.raises(ConflictError):
        orch.export(job.id, fmt="json", out_path=tmp_path / "exports")

    # 7. Approve every passage
    for p in passages:
        updated = orch.decide(p.id, "approve")
        assert updated.state == ApprovalState.APPROVED

    # 8. Export succeeds after approval
    exp_json = orch.export(job.id, fmt="json", out_path=tmp_path / "exports")
    assert Path(exp_json.path).is_file()
    assert exp_json.format == "json"

    exp_md = orch.export(job.id, fmt="markdown", out_path=tmp_path / "exports")
    assert Path(exp_md.path).is_file()
    assert exp_md.format == "markdown"

    # 9. Verify ordered job_events type sequence
    events = test_deps.db.query(
        "SELECT seq, type FROM job_events WHERE job_id = ? ORDER BY seq ASC",
        (job.id,),
    )
    event_types = [r[1] for r in events]

    # Verify key milestones occur in strict relative order
    expected_order = [
        "job.created",
        "batch.planned",
        "quota.reserved",
        "provider.called",
        "segments.evaluated",
        "edits.proposed",
        "approval.decided",
        "export.written",
    ]
    indices = [event_types.index(et) for et in expected_order]
    assert indices == sorted(indices), f"Event types not in monotonic order: {event_types}"


def test_pipeline_status_reporting(test_deps: PipelineDeps) -> None:
    orch = Orchestrator(test_deps)
    doc, _ = orch.ingest(FIXTURE_PDF, force=True)
    job = orch.create_job(doc.id, provider_id="mock", account_id="acc_mock")
    orch.plan(job.id)
    orch.dispatch(job.id)

    status = orch.status(job.id)
    assert status["job_id"] == job.id
    assert status["doc_id"] == doc.id
    assert status["provider_id"] == "mock.local"
    assert len(status["batches"]) >= 1
    assert status["events_count"] > 0
