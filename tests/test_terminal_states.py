"""CT-06: no dead ends — every hard failure lands in a persisted state with a recovery action."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.errors import (
    AespError,
    ErrorCode,
    NotFoundError,
    UnsupportedCapabilityError,
)
from aesp.core.models import JobState
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator

REPO = Path(__file__).resolve().parents[1]
FIXTURE_PDF = REPO / "fixtures" / "paper_a_v5_humanized_opus.pdf"


@pytest.fixture
def failing_deps(tmp_path: Path) -> PipelineDeps:
    config_dir = tmp_path / "config"
    shutil.copytree(REPO / "config", config_dir)
    row = {
        "id": "mock.failing",
        "kind": "mock",
        "priority": 1,
        "config": {"strategy": "identity", "fail_rate": 1.0},
        "capabilities": {"max_words_per_request": 3000, "max_items_per_request": 40},
    }
    (config_dir / "providers" / "failing.yaml").write_text(yaml.safe_dump([row]), encoding="utf-8")
    ctx = Context(db=Database.open(tmp_path / "fail.db"), config=ConfigStore.load(config_dir))
    return PipelineDeps.from_context(ctx)


def test_provider_error_terminates_job_with_recovery_action(failing_deps: PipelineDeps) -> None:
    orch = Orchestrator(failing_deps)
    doc, passages = orch.ingest(FIXTURE_PDF, force=True)
    assert len(passages) == 24

    job = orch.create_job(doc.id, provider_id="mock.failing", account_id="acc_mock")
    orch.plan(job.id)
    result = orch.dispatch(job.id)

    assert result.status == JobState.FAILED.value
    assert result.batches_failed >= 1

    events = failing_deps.db.events(job.id)
    types = [e["type"] for e in events]
    assert "batch.failed" in types
    assert "job.failed" in types

    job_failed = next(e for e in events if e["type"] == "job.failed")
    assert job_failed["payload"]["recovery_action"] in {"recover_batch", "replan"}
    assert job_failed["payload"]["recovery_options"]

    batch_failed = next(e for e in events if e["type"] == "batch.failed")
    assert batch_failed["payload"]["batch_id"].startswith("bat_")

    # Quota must not leak: the reservation is released, nothing is committed to the ledger.
    held = failing_deps.db.scalar("SELECT count(*) FROM reservations WHERE state = 'held'")
    assert held == 0
    row = failing_deps.db.scalar("SELECT count(*) FROM usage_ledger WHERE job_id = ?", (job.id,))
    assert row == 0


def test_job_is_retrievable_after_failure(failing_deps: PipelineDeps) -> None:
    orch = Orchestrator(failing_deps)
    doc, _ = orch.ingest(FIXTURE_PDF, force=True)
    job = orch.create_job(doc.id, provider_id="mock.failing", account_id="acc_mock")
    orch.plan(job.id)
    orch.dispatch(job.id)
    status = orch.status(job.id)
    assert status["state"] == JobState.FAILED.value
    assert status["job_id"] == job.id


def test_unknown_provider_is_a_clean_capability_error(failing_deps: PipelineDeps) -> None:
    orch = Orchestrator(failing_deps)
    doc, _ = orch.ingest(FIXTURE_PDF, force=True)
    with pytest.raises(AespError) as exc:
        failing_deps.provider("no.such.provider")
    assert exc.value.code in {ErrorCode.E_NOT_FOUND, ErrorCode.E_UNSUPPORTED_CAPABILITY}
    _ = doc


def test_missing_document_is_not_found(failing_deps: PipelineDeps) -> None:
    orch = Orchestrator(failing_deps)
    with pytest.raises((NotFoundError, UnsupportedCapabilityError, AespError)):
        orch.create_job("doc_does_not_exist", provider_id="mock", account_id="acc_mock")
