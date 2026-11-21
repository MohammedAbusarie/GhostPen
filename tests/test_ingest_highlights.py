"""Ingest contract tests against the frozen Turnitin fixture (no network, no PDF parsing)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aesp.ingest.segments import segments_for_passage, split_with_offsets, word_count

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "paper_a_highlights.json"


@pytest.fixture(scope="module")
def payload() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_extraction_report_matches_checked_in_numbers(payload: dict) -> None:
    report = payload["report"]
    assert report["pages"] == 16
    assert report["highlight_rects"] == 245
    assert report["unmatched_rects"] == 0, "every highlight rect must cover real text"
    assert report["passages"] == 24
    assert report["passage_words_total"] == 1704
    assert report["warnings"] == []


def test_passages_are_ordered_and_traceable(payload: dict) -> None:
    passages = payload["passages"]
    assert [p["order"] for p in passages] == list(range(len(passages)))
    assert [p["page"] for p in passages] == sorted(p["page"] for p in passages)
    for p in passages:
        x0, y0, x1, y1 = p["bbox"]
        assert x0 < x1 and y0 < y1
        assert p["page"] >= 3, "submission body starts after the cover/overview pages"
        assert p["highlight_color"] == "ai_flag"


def test_passages_carry_context_and_clean_text(payload: dict) -> None:
    passages = payload["passages"]
    with_context = [p for p in passages if p["context_before"] or p["context_after"]]
    assert len(with_context) >= len(passages) - 2
    for p in passages:
        assert p["text"] == p["text"].strip()
        assert "  " not in p["text"]
        assert "Page " not in p["text"], "page furniture must be stripped"
        assert "Submission ID" not in p["text"]
        assert "- " not in p["text"][:2], "no leading hyphen from a wrap"


def test_no_wrap_artifact_survives(payload: dict) -> None:
    text = " ".join(p["text"] for p in payload["passages"])
    assert "non-overlapping" in text, "hyphenated wrap must be preserved, not glued blindly"
    assert "nonoverlapping" not in text
    assert "parsing-guided" in text or "parsing-" not in text


def test_segments_split_within_passage_bounds(payload: dict) -> None:
    for p in payload["passages"][:6]:
        segs = segments_for_passage("pas_test", p["text"])
        assert segs, "every passage yields at least one segment"
        assert [s.order for s in segs] == list(range(len(segs)))
        prev_end = 0
        for s in segs:
            start, stop = s.char_span
            assert 0 <= start < stop <= len(p["text"])
            assert start >= prev_end
            prev_end = stop
            assert s.text.strip()


def test_abbreviation_is_not_a_sentence_boundary() -> None:
    parts = split_with_offsets("Smith et al. reported the result. It held across cameras.")
    assert len(parts) == 2
    assert parts[0][0].startswith("Smith et al.")


def test_tiny_fragment_merges_forward() -> None:
    parts = split_with_offsets("Yes. The retrieval accuracy falls when the body is occluded.")
    assert len(parts) == 1
    assert parts[0][0].startswith("Yes.")


def test_word_count_is_whitespace_based() -> None:
    assert word_count("  a  b\tc\n") == 3
