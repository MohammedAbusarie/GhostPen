"""Contract tests against the frozen live-session fixtures (humanize alternatives + scan scores)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aesp.core.models import ProviderCapabilities, ProviderRecord, RefineItem, SegmentStatus
from aesp.providers.builtin.stealth_web import StealthWebProvider

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _provider(**config_overrides: Any) -> StealthWebProvider:
    config = {
        "base_url": "https://humanizer.test",
        "endpoints": {"humanize": "/api/humanize", "scan": "/api/scan", "usage": "/api/usage"},
        "envelope": {"enabled": True, "key_prefix": "test-key"},
        "response": {
            "sentences_path": "sentences",
            "alternatives_field": "alternatives",
            "alternative_text_field": "sentence",
            "original_field": "original",
            "sentence_text_field": "sentence",
            "sentence_score_field": "score",
        },
        "thresholds": {"pass_below": 0.35, "flag_above": 0.6},
    }
    config.update(config_overrides)
    record = ProviderRecord(
        id="humanizerWeb.contract",
        kind="stealth_web",
        enabled=True,
        config=config,
        capabilities=ProviderCapabilities(max_words_per_request=1000, max_items_per_request=1),
    )
    return StealthWebProvider(record, None)


def test_humanize_request_shape_is_what_the_client_sends() -> None:
    request = _fixture("sw_humanize_request.json")
    assert set(request) >= {"text", "level", "model", "num_alternatives", "fp", "is_rehumanize", "requestId"}
    assert isinstance(request["level"], int)
    assert request["model"].startswith("ghost-")
    assert len(request["fp"]) == 32


def test_humanize_response_has_alternatives_not_scores() -> None:
    response = _fixture("sw_humanize_response.json")
    sentences = response["sentences"]
    assert sentences, "fixture must contain sentences"
    first = sentences[0]
    assert "alternatives" in first and "original" in first
    assert "score" not in first
    assert first["alternatives"][0]["sentence"]
    assert 0.0 <= float(first["alternatives"][0]["rank"]) <= 1.0
    assert response["usage"]["planName"] == "Free"
    assert response["usage"]["maxWords"] == 1000


def test_composer_takes_one_alternative_per_sentence_and_falls_back_to_original() -> None:
    response = _fixture("sw_humanize_response.json")
    provider = _provider()
    text, segments = provider._shape(response, response["sentences"], RefineItem(id="itm_1", text="x"))
    assert text
    assert segments == [], "the humanize family carries no per-sentence score"
    # A sentence with no alternatives must survive verbatim (the recorded fixture has one).
    empty = [s for s in response["sentences"] if not s["alternatives"]]
    if empty:
        assert empty[0]["original"].strip() in text


def test_scan_response_maps_scores_to_status() -> None:
    response = _fixture("sw_scan_response.json")
    provider = _provider()
    _, segments = provider._shape(response, response["sentences"], RefineItem(id="itm_1", text="x"))
    assert segments
    for segment, row in zip(segments, response["sentences"], strict=True):
        score = float(row["score"])
        expected = (
            SegmentStatus.PASSED
            if score <= 0.35
            else SegmentStatus.FLAGGED
            if score >= 0.6
            else SegmentStatus.PENDING
        )
        assert segment.status is expected
        assert segment.score == pytest.approx(score)


def test_mixed_fixture_contains_both_families() -> None:
    human = _fixture("sw_humanize_response.json")
    scan = _fixture("sw_scan_response.json")
    assert any("alternatives" in s for s in human["sentences"])
    assert all("score" in s for s in scan["sentences"])
    assert {"normal_score", "requestStatus", "usage"} <= set(scan)


def test_usage_paths_match_the_recorded_usage_block() -> None:
    response = _fixture("sw_scan_response.json")
    usage = response["usage"]
    assert usage["humanize"]["limit"] == 10
    assert usage["scan"]["limit"] == 10
    assert usage["planName"] in {"Free", "Starter", "Plus", "Pro", "Scale"}
    assert len(usage["usageDate"]) == 10
