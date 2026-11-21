"""BatchPlanner limit, order restoration, sentence-splitting, and fixture tests (SPEC-00 CT-07, CT-08)."""

from __future__ import annotations

import json
from pathlib import Path

from aesp.batch import (
    BatchPlanner,
    PlannerOptions,
    Reassembler,
    WireCodec,
    count_words,
    parse_part_instructions,
)
from aesp.core.ids import new_id
from aesp.core.models import (
    Passage,
    ProviderCapabilities,
    RefineResponse,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "fixtures" / "paper_a_highlights.json"


def _make_passage(order: int, word_target: int, *, prefix: str = "word") -> Passage:
    # Build sentences of 10 words each so word count is exact
    words: list[str] = []
    for idx in range(1, word_target + 1):
        if idx % 10 == 0 or idx == word_target:
            words.append(f"{prefix}{order}_{idx}.")
        else:
            words.append(f"{prefix}{order}_{idx}")
    text = " ".join(words)
    assert count_words(text) == word_target
    return Passage(
        id=f"pas_test_{order:03d}",
        doc_id="doc_test",
        order=order,
        page=1,
        bbox=(0.0, 0.0, 100.0, 100.0),
        text=text,
        context_before=f"Before passage {order}.",
        context_after=f"After passage {order}.",
    )


def test_word_and_item_caps_honoured_to_the_word_and_order_restored() -> None:
    # Passages with varied word counts: 10, 40, 20, 30, 25, 25 -> total 150 words
    passages = [
        _make_passage(0, 10),
        _make_passage(1, 40),
        _make_passage(2, 20),
        _make_passage(3, 30),
        _make_passage(4, 25),
        _make_passage(5, 25),
    ]
    caps = ProviderCapabilities(max_words_per_request=200, max_items_per_request=10)
    # Account limits cap words at 80; guardrail options cap words at 50 -> effective cap = 50 words
    account_limits = {"words_per_request": 80, "items_per_request": 3}
    opts = PlannerOptions(guardrail_words=50, guardrail_items=3)

    planner = BatchPlanner()
    batches = planner.plan("job_test", passages, caps, account_limits, opts)

    # FFD on (40, 30, 25, 25, 20, 10) with cap=50:
    # Bin 1: 40 (order 1) + 10 (order 0) = 50 words -> restored order inside bin: [order 0, order 1]
    # Bin 2: 30 (order 3) + 20 (order 2) = 50 words -> restored order inside bin: [order 2, order 3]
    # Bin 3: 25 (order 4) + 25 (order 5) = 50 words -> restored order inside bin: [order 4, order 5]
    assert len(batches) == 3
    for batch in batches:
        assert batch.words == 50
        assert batch.words <= 50
        assert len(batch.items) <= 3
        # Verify document order is strictly ascending inside each batch
        passage_orders = [int(bi.passage_id.split("_")[-1]) for bi in batch.items if bi.passage_id]
        assert passage_orders == sorted(passage_orders)

    assert [bi.passage_id for bi in batches[0].items] == ["pas_test_000", "pas_test_001"]
    assert [bi.passage_id for bi in batches[1].items] == ["pas_test_002", "pas_test_003"]
    assert [bi.passage_id for bi in batches[2].items] == ["pas_test_004", "pas_test_005"]


def test_item_cap_honoured_when_words_are_small() -> None:
    passages = [_make_passage(i, 5) for i in range(7)]
    caps = ProviderCapabilities(max_words_per_request=500, max_items_per_request=3)
    planner = BatchPlanner()
    batches = planner.plan("job_test", passages, caps, {}, PlannerOptions())

    assert len(batches) == 3
    assert [len(b.items) for b in batches] == [3, 3, 1]
    for b in batches:
        orders = [int(bi.passage_id.split("_")[-1]) for bi in b.items if bi.passage_id]
        assert orders == sorted(orders)


def test_oversized_passage_split_at_sentence_boundaries_with_context_handoff() -> None:
    s1 = "First sentence has exactly eight simple English words."
    s2 = "Second sentence also carries eight distinct English words."
    s3 = "Third sentence concludes with eight clear English words."
    full_text = f"{s1} {s2} {s3}"  # 24 words total (8 + 8 + 8)

    passage = Passage(
        id="pas_oversize_01",
        doc_id="doc_test",
        order=0,
        page=1,
        bbox=(0.0, 0.0, 10.0, 10.0),
        text=full_text,
        context_before="Outer preceding paragraph.",
        context_after="Outer following paragraph.",
    )

    # Cap at 16 words: Part 0 gets s1 + s2 (16 words), Part 1 gets s3 (8 words)
    caps = ProviderCapabilities(max_words_per_request=16, max_items_per_request=5)
    planner = BatchPlanner()
    batches = planner.plan("job_test", [passage], caps, {}, PlannerOptions())

    assert len(batches) == 2
    assert not planner.last_warnings

    item0_id = batches[0].items[0].id
    item1_id = batches[1].items[0].id
    r0 = planner.last_items_by_id[item0_id]
    r1 = planner.last_items_by_id[item1_id]

    assert r0.text == f"{s1} {s2}"
    assert r1.text == s3

    # Context hand-off verification
    assert r0.context_before == "Outer preceding paragraph."
    assert r0.context_after == s3
    assert r1.context_before == s2
    assert r1.context_after == "Outer following paragraph."

    meta0 = parse_part_instructions(r0.instructions)
    meta1 = parse_part_instructions(r1.instructions)
    assert meta0 == {"part_count": 2, "part_index": 0, "passage_id": "pas_oversize_01"}
    assert meta1 == {"part_count": 2, "part_index": 1, "passage_id": "pas_oversize_01"}


def test_single_oversize_sentence_never_splits_mid_sentence_and_warns() -> None:
    single_long_sentence = " ".join([f"token{i}" for i in range(25)]) + "."
    passage = Passage(
        id="pas_huge_sent",
        doc_id="doc_test",
        order=0,
        page=1,
        bbox=(0.0, 0.0, 10.0, 10.0),
        text=single_long_sentence,
    )
    caps = ProviderCapabilities(max_words_per_request=10, max_items_per_request=5)
    planner = BatchPlanner()
    batches = planner.plan("job_test", [passage], caps, {}, PlannerOptions())

    assert len(batches) == 1
    assert len(batches[0].items) == 1
    assert len(planner.last_warnings) == 1
    assert "oversize_sentence:passage=pas_huge_sent:words=25:cap=10" in planner.last_warnings[0]

    r_item = planner.last_items_by_id[batches[0].items[0].id]
    assert r_item.text == single_long_sentence
    meta = parse_part_instructions(r_item.instructions)
    assert meta is not None
    assert meta.get("oversize") is True


def test_planner_is_deterministic() -> None:
    passages = [_make_passage(i, (i * 13) % 35 + 5) for i in range(12)]
    caps = ProviderCapabilities(max_words_per_request=60, max_items_per_request=4)

    p1 = BatchPlanner()
    b1 = p1.plan("job_det", passages, caps, {"words_per_request": 60}, PlannerOptions())

    p2 = BatchPlanner()
    b2 = p2.plan("job_det", passages, caps, {"words_per_request": 60}, PlannerOptions())

    assert len(b1) == len(b2)
    for batch_a, batch_b in zip(b1, b2, strict=True):
        assert batch_a.words == batch_b.words
        assert [i.passage_id for i in batch_a.items] == [i.passage_id for i in batch_b.items]
        assert [i.words for i in batch_a.items] == [i.words for i in batch_b.items]


def test_real_fixture_paper_a_highlights_stays_under_2500_words_and_reassembles() -> None:
    raw_fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    raw_passages = raw_fixture["passages"]
    assert len(raw_passages) == 24

    caps = ProviderCapabilities(max_words_per_request=2500, max_items_per_request=40)
    account_limits = {"words_per_request": 2500}
    opts = PlannerOptions(guardrail_words=2500)

    planner = BatchPlanner()
    batches = planner.plan("job_fixture", raw_passages, caps, account_limits, opts)

    # 24 passages total ~1704 words, which fits into 1 batch under the 2500-word cap
    assert len(batches) >= 1
    total_words = 0
    total_items = 0
    for batch in batches:
        assert batch.words <= 2500
        assert len(batch.items) <= 40
        total_words += batch.words
        total_items += len(batch.items)

        # Round-trip the planned batch through WireCodec and Reassembler
        codec = WireCodec(caps.delimiters, format=caps.wire_format)
        req_items = planner.last_requests_by_batch[batch.id]
        wire_payload, _ = codec.encode(req_items)
        response = RefineResponse(
            batch_id=batch.id,
            provider_id="mock.local",
            request_id=new_id("request"),
            raw=wire_payload,
        )
        reassembled = Reassembler(codec=codec).reassemble(
            response, batch, planner.last_items_by_id
        )
        assert reassembled.integrity.ok
        assert len(reassembled.passages) == len(batch.items)

    assert total_items == 24
    assert 1650 <= total_words <= 1850
