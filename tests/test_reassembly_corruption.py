"""Reassembly corruption and recovery tests (SPEC-00 CT-09, CT-10, CT-11)."""

from __future__ import annotations

import json

import pytest

from aesp.batch import (
    Reassembler,
    WireCodec,
    format_part_instructions,
)
from aesp.core.errors import DelimiterIntegrityError
from aesp.core.ids import new_id
from aesp.core.models import (
    Batch,
    BatchItem,
    DelimiterSpec,
    RefineItem,
    RefineResponse,
    WireFormat,
)


def _make_batch_and_items() -> tuple[Batch, dict[str, RefineItem], list[str], list[str]]:
    batch_id = new_id("batch")
    p1 = new_id("passage")
    p2 = new_id("passage")
    p3 = new_id("passage")

    id1 = new_id("item")
    id2 = new_id("item")
    id3 = new_id("item")

    r_items = {
        id1: RefineItem(
            id=id1,
            text="Person re-identification (Re-ID) matches pedestrians across non-overlapping cameras in public safety systems.",
        ),
        id2: RefineItem(
            id=id2,
            text="Vision Transformer backbones link patch tokens globally through multi-head self-attention layers.",
        ),
        id3: RefineItem(
            id=id3,
            text="Random Erasing pastes uniform noise rectangles with sharp edges onto training images.",
        ),
    }

    b_items = [
        BatchItem(id=id1, batch_id=batch_id, passage_id=p1, words=13, order=0),
        BatchItem(id=id2, batch_id=batch_id, passage_id=p2, words=11, order=1),
        BatchItem(id=id3, batch_id=batch_id, passage_id=p3, words=12, order=2),
    ]
    batch = Batch(
        id=batch_id,
        job_id=new_id("job"),
        provider_id="mock.local",
        account_id="acc_default",
        items=b_items,
        words=36,
    )
    return batch, r_items, [id1, id2, id3], [p1, p2, p3]


def _make_response(batch: Batch, raw: str) -> RefineResponse:
    return RefineResponse(
        batch_id=batch.id,
        provider_id="mock.local",
        request_id=new_id("request"),
        raw=raw,
    )


def test_tags_stripped_recovered_by_count_based_split() -> None:
    batch, items_by_id, item_ids, passage_ids = _make_batch_and_items()
    # Tags completely stripped; 3 paragraphs in order
    raw = (
        "Person re-identification (Re-ID) finds pedestrians across separate cameras in safety systems.\n\n"
        "Vision Transformer backbones connect all patch tokens globally via self-attention layers.\n\n"
        "Random Erasing places uniform noise rectangles with sharp borders onto training images."
    )
    reassembler = Reassembler()
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert result.integrity.expected == 3
    assert result.integrity.recovered == 3
    assert result.strategy == "count_based_split"
    assert result.repairs == ["structural_resync", "count_based_split"]
    assert set(result.passages.keys()) == set(passage_ids)
    assert "separate cameras" in result.passages[passage_ids[0]]


def test_tags_stripped_and_reordered_recovered_by_semantic_realignment() -> None:
    batch, items_by_id, item_ids, passage_ids = _make_batch_and_items()
    # Tags stripped AND paragraphs shuffled (item 3 first, item 1 second, item 2 third)
    # Count-based split rejects positional misalignment and defers to semantic_realignment.
    raw = (
        "Random Erasing pastes uniform noise rectangles with sharp edges onto training pictures.\n\n"
        "Person re-identification (Re-ID) matches pedestrians across non-overlapping cameras in public safety systems.\n\n"
        "Vision Transformer backbones link patch tokens globally through multi-head self-attention layers."
    )
    reassembler = Reassembler()
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert result.strategy == "semantic_realignment"
    assert result.repairs == [
        "structural_resync",
        "count_based_split",
        "semantic_realignment",
    ]
    assert "Person re-identification" in result.passages[passage_ids[0]]
    assert "Vision Transformer" in result.passages[passage_ids[1]]
    assert "Random Erasing" in result.passages[passage_ids[2]]


def test_structural_resync_repairs_broken_tags_with_uuid_anchors() -> None:
    batch, items_by_id, item_ids, passage_ids = _make_batch_and_items()
    # Provider dropped XML tags and emitted `itm_xxx: text` lines
    raw = (
        f"{item_ids[0]}: Person re-identification matches pedestrians across cameras in safety systems.\n"
        f"{item_ids[1]}: Vision Transformer backbones link patch tokens globally through self-attention.\n"
        f"{item_ids[2]}: Random Erasing pastes uniform noise rectangles onto training images."
    )
    reassembler = Reassembler()
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert result.strategy == "structural_resync"
    assert "structural_resync" in result.repairs
    assert result.passages[passage_ids[0]].startswith("Person re-identification")


def test_duplicated_ids_raises_delimiter_integrity_error() -> None:
    batch, items_by_id, item_ids, _ = _make_batch_and_items()
    raw = (
        f'<AESP_ITEM id="{item_ids[0]}">First version of item 0.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[0]}">Second duplicate version of item 0.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[1]}">Refined item 1.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[2]}">Refined item 2.</AESP_ITEM>'
    )
    reassembler = Reassembler()
    with pytest.raises(DelimiterIntegrityError) as exc_info:
        reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    report = exc_info.value.details["integrity"]
    assert report["expected"] == 3
    assert report["duplicated"] == [item_ids[0]]


def test_swapped_ids_normalized_with_order_ok_false() -> None:
    batch, items_by_id, item_ids, passage_ids = _make_batch_and_items()
    # Provider returned valid XML tags but swapped item 0 and item 2 order
    raw = (
        f'<AESP_ITEM id="{item_ids[2]}">Random Erasing pastes uniform noise rectangles onto images.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[1]}">Vision Transformer backbones link patch tokens globally.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[0]}">Person re-identification matches pedestrians across cameras.</AESP_ITEM>'
    )
    reassembler = Reassembler()
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert result.integrity.order_ok is False
    assert "reorder_normalized" in result.repairs
    assert "Person re-identification" in result.passages[passage_ids[0]]
    assert "Vision Transformer" in result.passages[passage_ids[1]]
    assert "Random Erasing" in result.passages[passage_ids[2]]


def test_item_truncated_mid_word_raises_delimiter_integrity_error() -> None:
    batch, items_by_id, item_ids, _ = _make_batch_and_items()
    # Item 2 is cut off mid-word ("rectan") without terminal punctuation
    raw = (
        f'<AESP_ITEM id="{item_ids[0]}">Person re-identification matches pedestrians across cameras in safety systems.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[1]}">Vision Transformer backbones link patch tokens globally through self-attention.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[2]}">Random Erasing pastes uniform noise rectan</AESP_ITEM>'
    )
    reassembler = Reassembler()
    with pytest.raises(DelimiterIntegrityError) as exc_info:
        reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    report = exc_info.value.details["integrity"]
    assert item_ids[2] in report["missing"]
    assert any(f"truncated_item:{item_ids[2]}" == n for n in report["notes"])


def test_provider_prepends_prose_and_wraps_in_json_fence() -> None:
    batch, items_by_id, item_ids, passage_ids = _make_batch_and_items()
    json_payload = json.dumps(
        [
            {"id": item_ids[0], "text": "Person re-identification matches pedestrians across cameras."},
            {"id": item_ids[1], "text": "Vision Transformer backbones link patch tokens globally."},
            {"id": item_ids[2], "text": "Random Erasing pastes uniform noise rectangles onto images."},
        ],
        indent=2,
    )
    raw = f"Here is the refined text:\n```json\n{json_payload}\n```\nHope this helps!"

    codec = WireCodec(DelimiterSpec(), format=WireFormat.JSON_ARRAY)
    reassembler = Reassembler(codec=codec)
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert result.integrity.expected == 3
    assert result.integrity.recovered == 3
    assert result.strategy == "structural"
    assert result.passages[passage_ids[0]] == "Person re-identification matches pedestrians across cameras."


def test_extra_unknown_id_rejected_loudly() -> None:
    batch, items_by_id, item_ids, _ = _make_batch_and_items()
    extra_id = new_id("item")
    raw = (
        f'<AESP_ITEM id="{item_ids[0]}">Person re-identification matches pedestrians across cameras.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[1]}">Vision Transformer backbones link patch tokens globally.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[2]}">Random Erasing pastes uniform noise rectangles onto images.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{extra_id}">Hallucinated extra item from the model.</AESP_ITEM>'
    )
    reassembler = Reassembler()
    with pytest.raises(DelimiterIntegrityError) as exc_info:
        reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    report = exc_info.value.details["integrity"]
    assert report["unexpected"] == [extra_id]


def test_empty_item_rejected_loudly() -> None:
    batch, items_by_id, item_ids, _ = _make_batch_and_items()
    raw = (
        f'<AESP_ITEM id="{item_ids[0]}">Person re-identification matches pedestrians across cameras.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[1]}">   </AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[2]}">Random Erasing pastes uniform noise rectangles onto images.</AESP_ITEM>'
    )
    reassembler = Reassembler()
    with pytest.raises(DelimiterIntegrityError) as exc_info:
        reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    report = exc_info.value.details["integrity"]
    assert item_ids[1] in report["missing"]
    assert f"empty_text:{item_ids[1]}" in report["notes"]


def test_split_passage_parts_rejoined_and_overlap_deduplicated() -> None:
    batch_id = new_id("batch")
    passage_id = new_id("passage")
    id_part0 = new_id("item")
    id_part1 = new_id("item")

    items_by_id = {
        id_part0: RefineItem(
            id=id_part0,
            text="First sentence of the passage. Bridge sentence shared at boundary.",
            instructions=format_part_instructions(
                "", passage_id=passage_id, part_index=0, part_count=2
            ),
        ),
        id_part1: RefineItem(
            id=id_part1,
            text="Bridge sentence shared at boundary. Final sentence of the passage.",
            instructions=format_part_instructions(
                "", passage_id=passage_id, part_index=1, part_count=2
            ),
        ),
    }
    batch = Batch(
        id=batch_id,
        job_id=new_id("job"),
        provider_id="mock.local",
        account_id="acc_default",
        items=[
            BatchItem(id=id_part0, batch_id=batch_id, passage_id=passage_id, words=10, order=0),
            BatchItem(id=id_part1, batch_id=batch_id, passage_id=passage_id, words=10, order=1),
        ],
        words=20,
    )
    raw = (
        f'<AESP_ITEM id="{id_part0}">First sentence of the passage. Bridge sentence shared at boundary.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{id_part1}">Bridge sentence shared at boundary. Final sentence of the passage.</AESP_ITEM>'
    )
    reassembler = Reassembler()
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert result.passages[passage_id] == (
        "First sentence of the passage. Bridge sentence shared at boundary. Final sentence of the passage."
    )


def test_skipped_item_restored_verbatim_when_valid_framing() -> None:
    batch, items_by_id, item_ids, passage_ids = _make_batch_and_items()
    # Provider returned valid XML tags for item 0 and item 2, skipping item 1
    raw = (
        f'<AESP_ITEM id="{item_ids[0]}">Person re-identification matches pedestrians across cameras.</AESP_ITEM>\n'
        f'<AESP_ITEM id="{item_ids[2]}">Random Erasing pastes uniform noise rectangles onto images.</AESP_ITEM>'
    )
    reassembler = Reassembler()
    result = reassembler.reassemble(_make_response(batch, raw), batch, items_by_id)

    assert result.integrity.ok
    assert f"verbatim_restore:{item_ids[1]}" in result.repairs
    assert result.passages[passage_ids[1]] == items_by_id[item_ids[1]].text

