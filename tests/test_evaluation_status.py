"""Status dialect parsing: markers, JSON, fenced JSON, prose, unknown labels and ids."""

from __future__ import annotations

from aesp.core.models import SegmentStatus
from aesp.evaluate import StatusMapper

IDS = ["seg_a", "seg_b"]


def test_marker_dialect_maps_per_sentence() -> None:
    text = (
        "[SEG:seg_a:FLAGGED] The model was used to produce the draft.\n"
        "[SEG:seg_b:PASSED] The results were reviewed manually."
    )
    parsed = StatusMapper({}).from_response(text, IDS)
    assert parsed.strategy == "markers"
    assert parsed.mapping["seg_a"].status is SegmentStatus.FLAGGED
    assert parsed.mapping["seg_b"].status is SegmentStatus.PASSED
    assert parsed.warnings == []


def test_trailing_status_marker_uses_same_line_segment() -> None:
    text = "[SEG:seg_b:PASSED] A short sentence. [[status=flagged]]"
    parsed = StatusMapper({}).from_response(text, IDS)
    assert parsed.mapping["seg_b"].status is SegmentStatus.FLAGGED


def test_fenced_json_is_parsed() -> None:
    text = (
        "Sure, here is the verdict.\n\n"
        '```json\n{"segments": [{"id": "seg_a", "status": "flagged", "score": 0.2,'
        ' "reasons": ["still detected"]}]}\n```\n'
    )
    parsed = StatusMapper({}).from_response(text, IDS)
    assert parsed.strategy == "fenced_json"
    assert parsed.mapping["seg_a"].status is SegmentStatus.FLAGGED
    assert parsed.mapping["seg_a"].score == 0.2


def test_json_embedded_in_prose_is_found() -> None:
    text = 'Result follows: {"segments": [{"id": "seg_b", "status": "passed", "score": 0.95}]} done.'
    parsed = StatusMapper({}).from_response(text, IDS)
    assert parsed.strategy == "prose_json"
    assert parsed.mapping["seg_b"].status is SegmentStatus.PASSED


def test_unknown_label_becomes_pending_not_an_exception() -> None:
    parsed = StatusMapper({}).from_response("[SEG:seg_a:banana] Text.", IDS)
    result = parsed.mapping["seg_a"]
    assert result.status is SegmentStatus.PENDING
    assert any("unmapped" in reason for reason in result.reasons)


def test_unknown_id_is_dropped_and_reported() -> None:
    text = "[SEG:seg_invented:FLAGGED] Text the caller never issued."
    parsed = StatusMapper({}).from_response(text, IDS)
    assert "seg_invented" not in parsed.mapping
    assert any("seg_invented" in warning for warning in parsed.warnings)


def test_repeated_observations_merge_by_severity() -> None:
    text = (
        "[SEG:seg_a:PASSED] First sentence.\n"
        "[SEG:seg_a:FLAGGED] First sentence again.\n"
        "[SEG:seg_b:PASSED] Second sentence."
    )
    parsed = StatusMapper({}).from_response(text, IDS)
    assert parsed.mapping["seg_a"].status is SegmentStatus.FLAGGED
    assert parsed.mapping["seg_b"].status is SegmentStatus.PASSED


def test_configured_labels_are_data_driven() -> None:
    config = {
        "labels": {
            "flag": ["FLAGGED", "still detected", "high risk"],
            "pass": ["PASSED", "clean"],
        }
    }
    parsed = StatusMapper(config).from_response(
        "[SEG:seg_a:still detected] Text.\n[SEG:seg_b:clean] Text.", IDS
    )
    assert parsed.mapping["seg_a"].status is SegmentStatus.FLAGGED
    assert parsed.mapping["seg_b"].status is SegmentStatus.PASSED


def test_empty_response_is_a_clean_noop() -> None:
    parsed = StatusMapper({}).from_response("", IDS)
    assert parsed.mapping == {}
    assert parsed.strategy == "none"
