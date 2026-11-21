"""Passage verdicts and offline heuristics."""

from __future__ import annotations

from aesp.core.models import Passage, Segment, SegmentResult, SegmentStatus
from aesp.evaluate import QualityGate

CLEAN = (
    "We measured throughput on eight nodes. The median latency fell by nineteen percent. "
    "A second experiment confirmed the trend on different hardware."
)


def _passage(text: str, *, orders: int = 3) -> Passage:
    words = text.split()
    size = max(1, len(words) // orders)
    segments = []
    for index in range(orders):
        chunk = words[index * size : (index + 1) * size]
        segments.append(
            Segment(
                id=f"seg_{index}",
                passage_id="pas_1",
                order=index,
                text=" ".join(chunk),
                char_span=(0, len(text)),
            )
        )
    return Passage(
        id="pas_1",
        doc_id="doc_1",
        order=0,
        page=1,
        bbox=(0.0, 0.0, 1.0, 1.0),
        text=text,
        segments=segments,
    )


def test_flagged_segment_flags_the_passage() -> None:
    passage = _passage(CLEAN)
    results = [
        SegmentResult(id="seg_0", status=SegmentStatus.FLAGGED, score=0.2),
        SegmentResult(id="seg_1", status=SegmentStatus.PASSED, score=0.9),
        SegmentResult(id="seg_2", status=SegmentStatus.PASSED, score=0.9),
    ]
    verdict = QualityGate().evaluate(passage, results)
    assert verdict.status is SegmentStatus.FLAGGED
    assert verdict.flagged_count == 1
    assert verdict.worst_score == 0.2


def test_all_passed_and_changed_is_refined() -> None:
    passage = _passage(CLEAN)
    results = [SegmentResult(id=s.id, status=SegmentStatus.PASSED) for s in passage.segments]
    verdict = QualityGate().evaluate(passage, results, refined=CLEAN + " Extra closing note.")
    assert verdict.status is SegmentStatus.REFINED
    assert verdict.flagged_count == 0


def test_original_segments_are_not_mutated() -> None:
    passage = _passage(CLEAN)
    before = [segment.status for segment in passage.segments]
    results = [SegmentResult(id=s.id, status=SegmentStatus.FLAGGED) for s in passage.segments]
    QualityGate().evaluate(passage, results)
    assert [segment.status for segment in passage.segments] == before


def test_score_threshold_from_config_promotes_to_flagged() -> None:
    passage = _passage(CLEAN)
    results = [SegmentResult(id=s.id, status=SegmentStatus.PASSED, score=0.8) for s in passage.segments]
    verdict = QualityGate({"score_below": 0.9}).evaluate(passage, results)
    assert verdict.status is SegmentStatus.FLAGGED
    assert verdict.flagged_count == len(passage.segments)


def test_repetitive_text_triggers_heuristics() -> None:
    repetitive = "The cat sat on the mat. " * 4
    metrics = QualityGate().heuristics(repetitive)
    assert metrics["repeated_ngram_ratio"] > 0.3
    assert metrics["triggered"] is True


def test_clean_text_does_not_trigger_heuristics() -> None:
    metrics = QualityGate().heuristics(CLEAN)
    assert metrics["repeated_ngram_ratio"] < 0.1
    assert metrics["triggered"] is False


def test_no_provider_feedback_lets_heuristics_decide() -> None:
    repetitive = _passage("The cat sat on the mat. " * 4)
    flagged = QualityGate().evaluate(repetitive, [])
    assert flagged.status is SegmentStatus.FLAGGED
    clean = QualityGate().evaluate(_passage(CLEAN), [])
    assert clean.status is SegmentStatus.PASSED


def test_defaults_apply_without_config() -> None:
    gate = QualityGate()
    assert gate.config["score_below"] == 0.6
    assert gate.config["heuristics"]["phrases"] == []


def test_configured_tell_phrases_flag_the_passage() -> None:
    text = "First and foremost, the pipeline is robust. We then measured latency."
    gate = QualityGate({"heuristics": {"phrases": ["first and foremost"]}})
    verdict = gate.evaluate(_passage(text, orders=2), [])
    assert verdict.status is SegmentStatus.FLAGGED
    assert any("tell-phrase" in reason for reason in verdict.reasons)


def test_unknown_ids_are_dropped_and_missing_ones_are_pending() -> None:
    passage = _passage(CLEAN)
    results = [SegmentResult(id="seg_invented", status=SegmentStatus.FLAGGED)]
    verdict = QualityGate().evaluate(passage, results)
    assert [result.id for result in verdict.segments] == [s.id for s in passage.segments]
    assert all(result.status is SegmentStatus.PENDING for result in verdict.segments)
    assert any("seg_invented" in reason for reason in verdict.reasons)
