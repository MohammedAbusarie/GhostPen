"""Tests for pipeline export layer (SPEC-00 §10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.errors import ConflictError
from aesp.core.models import (
    ApprovalPayload,
    ApprovalState,
    GuardrailReport,
    Job,
    JobState,
    MicroEdit,
    Passage,
)
from aesp.export.json_export import JsonExporter
from aesp.export.markdown_export import MarkdownExporter
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator
from aesp.postedit.diff import hunks as diff_hunks


@pytest.fixture
def sample_data() -> tuple[Job, list[Passage], list[ApprovalPayload]]:
    now = datetime.now(UTC)
    job = Job(
        id="job_01TESTJOB0000000000000000",
        doc_id="doc_01TESTDOC0000000000000000",
        provider_id="mock.local",
        account_id="acc_mock",
        state=JobState.COMPLETED,
        created_at=now,
        updated_at=now,
    )
    p1 = Passage(
        id="pas_01TESTPAS1000000000000000",
        doc_id=job.doc_id,
        order=0,
        page=1,
        bbox=(50.0, 100.0, 500.0, 200.0),
        text="Original passage text which requires editing.",
        refined_text="Original passage text that requires editing.",
    )
    edit1 = MicroEdit(
        id="edt_01TESTEDT1000000000000000",
        segment_id="seg_1",
        op="replace_token",
        span=(22, 27),
        before="which",
        after="that",
        reason_code="GRAMMAR",
        risk="low",
        justification="Prefer that over which",
    )
    a1 = ApprovalPayload(
        passage_id=p1.id,
        original=p1.text,
        refined=p1.refined_text,
        edited=p1.refined_text,
        hunks=diff_hunks(p1.text, p1.refined_text),
        edits=[edit1],
        guardrail_report=GuardrailReport(accepted=[edit1.id]),
        state=ApprovalState.APPROVED,
    )
    return job, [p1], [a1]


def test_json_export_shape(tmp_path: Path, sample_data: tuple[Job, list[Passage], list[ApprovalPayload]]) -> None:
    job, passages, approvals = sample_data
    exporter = JsonExporter()
    out_file = exporter.export(job, passages, approvals, out_dir=tmp_path)

    assert Path(out_file).is_file()
    assert out_file.endswith(f"{job.id}.json")

    data = json.loads(Path(out_file).read_text(encoding="utf-8"))
    assert "job" in data
    assert data["job"]["id"] == job.id
    assert "passages" in data
    assert len(data["passages"]) == 1
    assert data["passages"][0]["id"] == passages[0].id
    assert "approvals" in data
    assert len(data["approvals"]) == 1
    assert "summary" in data
    assert data["summary"]["passages"] == 1
    assert data["summary"]["approvals"] == 1
    assert data["summary"]["approved"] == 1
    assert data["summary"]["partially_approved"] == 0


def test_markdown_export_shape(tmp_path: Path, sample_data: tuple[Job, list[Passage], list[ApprovalPayload]]) -> None:
    job, passages, approvals = sample_data
    exporter = MarkdownExporter()
    out_file = exporter.export(job, passages, approvals, out_dir=tmp_path)

    assert Path(out_file).is_file()
    assert out_file.endswith(f"{job.id}.md")

    content = Path(out_file).read_text(encoding="utf-8")
    assert f"# AESP review — {job.id}" in content
    assert f"## Passage {passages[0].order} (page {passages[0].page})" in content
    assert "### Original" in content
    assert passages[0].text in content
    assert "### Refined draft" in content
    assert passages[0].refined_text in content
    assert "### Proposed edits" in content
    assert "### Final text" in content


def test_export_refusal_when_approval_pending(tmp_path: Path) -> None:
    db = Database.open(tmp_path / "test.db")
    config = ConfigStore.load("config")
    ctx = Context(db=db, config=config)
    deps = PipelineDeps.from_context(ctx)
    orch = Orchestrator(deps)

    fixture_pdf = Path("fixtures/paper_a_v5_humanized_opus.pdf")
    doc, passages = orch.ingest(fixture_pdf, force=True)
    job = orch.create_job(doc.id, "mock", "acc_mock")
    orch.plan(job.id)
    orch.dispatch(job.id)
    orch.propose_edits(job.id)

    # All passages are currently in 'proposed' state, not approved
    with pytest.raises(ConflictError) as exc_info:
        orch.export(job.id, fmt="json", out_path=tmp_path)
    assert "Approvals incomplete" in str(exc_info.value)
