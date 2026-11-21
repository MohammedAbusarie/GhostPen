"""Tests for post-edit guardrails (SPEC-00 §9, CT-12 … CT-16).

Covers individual rule checks (R-SPAN, R-OP, CT-12, CT-13, CT-14, CT-15, R-OVERLAP),
rejection payload contract (CT-16), copy-on-write invariants, cumulative rewrite
detection, and the deterministic offline editor.
"""

from __future__ import annotations

import re
from typing import Literal

from aesp.core.models import EditOp, MicroEdit, Passage, ReasonCode, Segment
from aesp.postedit.guardrails import (
    DeterministicEditor,
    GuardrailValidator,
    deterministic_id,
)


def _make_passage(text: str, passage_id: str = "pas_01ABCDE") -> Passage:
    segment = Segment(
        id=f"seg_{passage_id}_0",
        passage_id=passage_id,
        order=0,
        text=text,
        char_span=(0, len(text)),
    )
    return Passage(
        id=passage_id,
        doc_id="doc_01ABCDE",
        order=0,
        page=1,
        bbox=(0.0, 0.0, 1.0, 1.0),
        text=text,
        segments=[segment],
    )


def _make_edit(
    edit_id: str,
    refined: str,
    before: str,
    after: str,
    *,
    op: EditOp = "replace_token",
    reason_code: ReasonCode = "GRAMMAR",
    risk: Literal["low", "medium", "high"] = "low",
    justification: str = "Correct grammar defect in refined text.",
    span_override: tuple[int, int] | None = None,
    segment_id: str = "seg_pas_01ABCDE_0",
) -> MicroEdit:
    if span_override is not None:
        span = span_override
    else:
        m = re.search(rf"\b{re.escape(before)}\b", refined)
        start = m.start() if m is not None else refined.index(before)
        span = (start, start + len(before))
    return MicroEdit(
        id=edit_id,
        segment_id=segment_id,
        op=op,
        span=span,
        before=before,
        after=after,
        reason_code=reason_code,
        justification=justification,
        risk=risk,
    )


def test_accepted_edit() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    edit = _make_edit(
        deterministic_id("edt", "accepted"),
        refined,
        "manually",
        "carefully",
        reason_code="GRAMMAR",
    )
    report = validator.validate(passage, refined, [edit])
    assert edit.id in report.accepted
    assert report.clean is True


def test_ct12_token_budget() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    edit = _make_edit(
        deterministic_id("edt", "ct12"),
        refined,
        "reviewed manually by",
        "checked carefully by",
    )
    report = validator.validate(passage, refined, [edit])
    assert edit.id not in report.accepted
    assert any(r["edit_id"] == edit.id and r["rule"] == "CT-12" for r in report.rejected)


def test_ct13_sentence_boundary() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    edit = _make_edit(
        deterministic_id("edt", "ct13"),
        refined,
        "reviewed",
        "reviewed.",
    )
    report = validator.validate(passage, refined, [edit])
    assert edit.id not in report.accepted
    assert any(r["edit_id"] == edit.id and r["rule"] == "CT-13" for r in report.rejected)


def test_ct14_protected_number() -> None:
    refined = "The sample contained 42 units of material."
    passage = _make_passage(refined)
    validator = GuardrailValidator()

    rejected_edit = _make_edit(
        deterministic_id("edt", "ct14_rejected"),
        refined,
        "42",
        "43",
        reason_code="GRAMMAR",
        risk="low",
    )
    report_rejected = validator.validate(passage, refined, [rejected_edit])
    assert rejected_edit.id not in report_rejected.accepted
    assert any(
        r["edit_id"] == rejected_edit.id and r["rule"] == "CT-14"
        for r in report_rejected.rejected
    )

    accepted_edit = _make_edit(
        deterministic_id("edt", "ct14_accepted"),
        refined,
        "42",
        "43",
        reason_code="FACTUAL_ACCURACY",
        risk="high",
    )
    report_accepted = validator.validate(passage, refined, [accepted_edit])
    assert accepted_edit.id in report_accepted.accepted


def test_r_overlap() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    edit1 = _make_edit(
        deterministic_id("edt", "overlap_1"),
        refined,
        "reviewed",
        "examined",
    )
    edit2 = _make_edit(
        deterministic_id("edt", "overlap_2"),
        refined,
        "reviewed manually",
        "examined carefully",
    )
    report = validator.validate(passage, refined, [edit1, edit2])
    assert edit1.id in report.accepted
    assert edit2.id not in report.accepted
    assert any(
        r["edit_id"] == edit2.id and r["rule"] == "R-OVERLAP"
        for r in report.rejected
    )


def test_r_span() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    edit = _make_edit(
        deterministic_id("edt", "r_span"),
        refined,
        "nonsense",
        "something",
        span_override=(0, 8),
    )
    report = validator.validate(passage, refined, [edit])
    assert edit.id not in report.accepted
    assert any(
        r["edit_id"] == edit.id and r["rule"] == "R-SPAN"
        for r in report.rejected
    )


def test_cumulative_rewrite() -> None:
    refined = "We tested alpha beta gamma delta epsilon zeta eta theta."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    pairs = [
        ("alpha", "one"),
        ("beta", "two"),
        ("gamma", "three"),
        ("delta", "four"),
        ("epsilon", "five"),
        ("zeta", "six"),
        ("eta", "seven"),
        ("theta", "eight"),
    ]
    edits = [
        _make_edit(
            deterministic_id("edt", f"cum_{i}"),
            refined,
            before,
            after,
            reason_code="GRAMMAR",
        )
        for i, (before, after) in enumerate(pairs)
    ]
    report = validator.validate(passage, refined, edits)
    assert report.would_be_rewrite is True
    assert len(report.accepted) == 0
    assert len(report.rejected) == len(edits)
    for edit in edits:
        assert any(
            r["edit_id"] == edit.id and r["rule"] == "CT-15"
            for r in report.rejected
        )


def test_rejected_edit_leaves_draft_untouched() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    bad_edit = _make_edit(
        deterministic_id("edt", "rejected_touch"),
        refined,
        "nonsense",
        "something",
        span_override=(0, 8),
    )
    report = validator.validate(passage, refined, [bad_edit])
    assert report.accepted == []
    applied = validator.apply(refined, [])
    assert applied == refined


def test_rejection_record_shape() -> None:
    refined = "The results were reviewed manually by the team."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    bad_edit = _make_edit(
        deterministic_id("edt", "shape_test"),
        refined,
        "nonsense",
        "something",
        span_override=(0, 8),
    )
    report = validator.validate(passage, refined, [bad_edit])
    assert len(report.rejected) == 1
    record = report.rejected[0]
    assert record["edit_id"] == bad_edit.id
    assert record["rule"] == "R-SPAN"
    assert isinstance(record["detail"], str) and record["detail"]
    assert "edit_id" in record and "rule" in record and "detail" in record


def test_realistic_rewrite() -> None:
    refined = "The system demonstrates substantial improvements in latency."
    passage = _make_passage(refined)
    validator = GuardrailValidator()
    edit = _make_edit(
        deterministic_id("edt", "realistic_rewrite"),
        refined,
        "demonstrates substantial",
        "shows big",
    )
    report = validator.validate(passage, refined, [edit])
    assert report.clean is False


def test_offline_editor_stays_clean() -> None:
    refined = "The  results were reviewed."
    passage = _make_passage(refined)
    editor = DeterministicEditor()
    proposed = editor.propose(passage, refined)
    assert len(proposed) <= 1
    assert len(proposed) == 1
    validator = GuardrailValidator()
    report = validator.validate(passage, refined, proposed)
    assert report.clean is True
