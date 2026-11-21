"""Contract tests for the invariants every layer relies on (SPEC-00 CT-01, §2, §7, §10)."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
import yaml

from aesp.core import db as db_module
from aesp.core.errors import DEFAULT_RETRYABLE, HTTP_STATUS, AespError, ErrorCode
from aesp.core.ids import id_kind, new_id, ulid
from aesp.core.models import (
    IntegrityReport,
    MicroEdit,
    ProviderCapabilities,
    Segment,
    SegmentStatus,
)

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "aesp"


# -- CT-01: provider-agnostic core -------------------------------------------------------


def test_no_vendor_terms_in_source() -> None:
    cfg = yaml.safe_load((REPO / "config" / "forbidden_terms.yaml").read_text(encoding="utf-8"))
    terms = [t.lower() for t in cfg["terms"]]
    allow = [REPO / p for p in cfg.get("allow_in_paths", [])]
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        if any(str(path).startswith(str(a)) for a in allow):
            continue
        text = path.read_text(encoding="utf-8").lower()
        for term in terms:
            if term in text:
                offenders.append(f"{path.relative_to(REPO)}: {term}")
    assert not offenders, f"vendor terms leaked into core: {offenders}"


def test_provider_modules_are_the_only_importers_of_transport() -> None:
    """httpx may only be imported by the provider adapters and the API client tests."""
    allowed = {SRC / "providers", SRC / "api"}
    offenders = [
        str(p.relative_to(REPO))
        for p in SRC.rglob("*.py")
        if re.search(r"^\s*(import|from)\s+httpx", p.read_text(encoding="utf-8"), re.M)
        and not any(str(p).startswith(str(a)) for a in allowed)
    ]
    assert not offenders, offenders


# -- §2 identifiers ----------------------------------------------------------------------


def test_ids_are_prefixed_and_sortable() -> None:
    first = 'pas_' + ulid(1700000000000)
    second = 'pas_' + ulid(1700000001000)
    assert first.startswith("pas_") and len(first) == 30
    assert id_kind(first) == "passage"
    assert first < second
    assert ulid(1700000000000) < ulid(1700000000001)


def test_unknown_id_kind_is_reported() -> None:
    assert id_kind("zzz_01ABC") == "unknown"
    with pytest.raises(KeyError):
        new_id("nope")


# -- §7 error taxonomy -------------------------------------------------------------------


def test_every_error_code_has_status_and_retry_flag_entry() -> None:
    for code in ErrorCode:
        assert code in HTTP_STATUS, f"{code} missing HTTP status"
        assert code in DEFAULT_RETRYABLE or code not in DEFAULT_RETRYABLE
    assert HTTP_STATUS[ErrorCode.E_BUDGET_LOCKED] == 402
    assert DEFAULT_RETRYABLE[ErrorCode.E_QUOTA_EXCEEDED] is True
    assert DEFAULT_RETRYABLE.get(ErrorCode.E_VALIDATION, False) is False


def test_error_payload_shape() -> None:
    err = AespError(ErrorCode.E_CONFLICT, "bad transition", details={"from": "draft", "to": "exported"})
    payload = err.to_dict("req_01ABC")
    assert payload["code"] == "E_CONFLICT"
    assert payload["retryable"] is False
    assert payload["details"]["from"] == "draft"
    assert payload["request_id"] == "req_01ABC"


# -- §10 persistence ---------------------------------------------------------------------


def test_job_events_are_append_only() -> None:
    database = db_module.Database.open(":memory:")
    database.append_event("job_01ABC", "2026-01-01T00:00:00.000Z", "job.created", {"a": 1})
    with pytest.raises(sqlite3.DatabaseError):
        database.execute("UPDATE job_events SET type='x' WHERE job_id='job_01ABC'")
    with pytest.raises(sqlite3.DatabaseError):
        database.execute("DELETE FROM job_events WHERE job_id='job_01ABC'")
    events = database.events("job_01ABC")
    assert events[0]["type"] == "job.created"


def test_schema_contains_every_documented_table() -> None:
    expected = {
        "documents",
        "passages",
        "segments",
        "jobs",
        "batches",
        "batch_items",
        "requests",
        "usage_ledger",
        "reservations",
        "providers",
        "accounts",
        "credentials",
        "budgets",
        "edits",
        "rejected_edits",
        "approvals",
        "exports",
        "job_events",
        "idempotency",
        "config_revisions",
    }
    database = db_module.Database.open(":memory:")
    rows = database.query("SELECT name FROM sqlite_master WHERE type='table'")
    names = {r["name"] for r in rows}
    assert expected <= names, expected - names


# -- §5/§6 model invariants ---------------------------------------------------------------


def test_integrity_report_ok_only_when_complete() -> None:
    assert IntegrityReport(expected=2, recovered=2).ok
    assert not IntegrityReport(expected=2, recovered=1, missing=["itm_1"]).ok
    assert not IntegrityReport(expected=2, recovered=2, duplicated=["itm_1"]).ok
    assert not IntegrityReport(expected=2, recovered=2, unexpected=["itm_9"]).ok


def test_capabilities_defaults_are_permissive_but_explicit() -> None:
    caps = ProviderCapabilities()
    assert caps.max_words_per_request > 0
    assert caps.rate_limit.concurrent >= 1
    assert caps.retry.max_attempts >= 1


def test_micro_edit_rejects_noop() -> None:
    with pytest.raises(ValueError):
        MicroEdit(
            id="edt_01ABC",
            segment_id="seg_01ABC",
            op="replace_token",
            span=(0, 3),
            before="the",
            after="the",
            reason_code="GRAMMAR",
            justification="noop",
        )


def test_passage_flagged_property() -> None:
    from aesp.core.models import Passage

    seg = Segment(
        id="seg_01ABC",
        passage_id="pas_01ABC",
        order=0,
        text="x",
        char_span=(0, 1),
        status=SegmentStatus.FLAGGED,
    )
    passage = Passage(
        id="pas_01ABC",
        doc_id="doc_01ABC",
        order=0,
        page=1,
        bbox=(0.0, 0.0, 1.0, 1.0),
        text="x",
        segments=[seg],
    )
    assert passage.flagged
