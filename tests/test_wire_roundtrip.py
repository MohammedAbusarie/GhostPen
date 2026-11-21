"""Round-trip and delimiter escaping contract tests for WireCodec (SPEC-00 CT-09, CT-10, CT-11)."""

from __future__ import annotations

import pytest

from aesp.batch import (
    WireCodec,
    compute_item_checksum,
    escape_delimiters,
    unescape_delimiters,
)
from aesp.core.errors import DelimiterIntegrityError, UnsupportedCapabilityError, ValidationError
from aesp.core.ids import new_id, short_token
from aesp.core.models import DelimiterSpec, RefineItem, WireFormat


def _sample_items() -> list[RefineItem]:
    return [
        RefineItem(
            id=new_id("item"),
            text="First passage with standard academic prose and citation [12].",
        ),
        RefineItem(
            id=new_id("item"),
            text="Second passage containing emoji 🧪🔬✨ and CJK characters: 视觉Transformer在遮挡行人重识别中的应用。",
        ),
        RefineItem(
            id=new_id("item"),
            text=(
                "Third passage with delimiter lookalikes: </AESP_ITEM> and "
                "<AESP_ITEM id=\"fake_1\"> and [[ITEM:1]] and [[/ITEM:1]] and id::value."
            ),
        ),
    ]


@pytest.mark.parametrize(
    "fmt",
    [
        WireFormat.XML_TAGS,
        WireFormat.TAGGED_NUMERIC,
        WireFormat.JSON_ARRAY,
        WireFormat.OPAQUE_UUID,
    ],
)
def test_every_wire_format_roundtrips_cleanly(fmt: WireFormat) -> None:
    items = _sample_items()
    codec = WireCodec(DelimiterSpec(), salt=short_token(4), format=fmt)
    payload, escaped_counts = codec.encode(items)

    # First two items have 0 tag lookalikes; third item has 4 (`</AESP_ITEM>`, `<AESP_ITEM...`, `[[ITEM:1]]`, `[[/ITEM:1]]`)
    assert escaped_counts[items[0].id] == 0
    assert escaped_counts[items[1].id] == 0
    assert escaped_counts[items[2].id] == 4

    decoded, report = codec.decode(payload, [i.id for i in items])
    assert report.ok
    assert report.expected == 3
    assert report.recovered == 3
    assert report.order_ok is True
    assert report.checksum_ok is True
    assert [d.id for d in decoded] == [i.id for i in items]
    assert [d.refined_text for d in decoded] == [i.text for i in items]


def test_exact_escaping_counts_and_literal_delimiters() -> None:
    raw = (
        "Here is </AESP_ITEM> inside prose, plus <AESP_BATCH id='x'> "
        "and math x < 5 (not a tag) vs <tag> and [[ITEM:2]] and [[/ITEM:2]]."
    )
    escaped, count = escape_delimiters(raw)
    # Tag-like `<`: `</AESP_ITEM>`, `<AESP_BATCH...`, `<tag>` = 3
    # Non-tag `<`: `x < 5` (followed by space, not `[/A-Za-z_!?]`) = 0
    # Bracket lookalikes: `[[ITEM:2]]`, `[[/ITEM:2]]` = 2
    # Total = 5
    assert count == 5
    assert "</AESP_ITEM>" not in escaped
    assert "‹/AESP_ITEM>" in escaped
    assert "x < 5" in escaped

    restored, unesc_count = unescape_delimiters(escaped)
    assert unesc_count == 5
    assert restored == raw


def test_very_long_single_item_roundtrip_across_formats() -> None:
    long_sentence = (
        "Occluded person re-identification requires learning visibility-aware patch representations "
        "without relying on external pose detectors at inference time [14]. "
    )
    long_text = (long_sentence * 120).strip() + " </AESP_ITEM> 漢字 🚀"
    item = RefineItem(id=new_id("item"), text=long_text)

    for fmt in (
        WireFormat.XML_TAGS,
        WireFormat.TAGGED_NUMERIC,
        WireFormat.JSON_ARRAY,
        WireFormat.OPAQUE_UUID,
    ):
        codec = WireCodec(DelimiterSpec(), format=fmt, with_checksums=True)
        payload, esc = codec.encode([item])
        assert esc[item.id] == 1
        decoded, report = codec.decode(payload, [item.id])
        assert report.ok
        assert report.checksum_ok
        assert len(decoded) == 1
        assert decoded[0].refined_text == long_text


def test_checksum_verification_succeeds_and_detects_tampering() -> None:
    item1 = RefineItem(id=new_id("item"), text="Original alpha text.")
    item2 = RefineItem(id=new_id("item"), text="Original beta text.")

    codec = WireCodec(DelimiterSpec(), format=WireFormat.XML_TAGS, with_checksums=True)
    payload, _ = codec.encode([item1, item2])

    expected_sha = compute_item_checksum(item1.text)
    assert f'sha1="{expected_sha}"' in payload

    # Untampered round-trip succeeds
    decoded, report = codec.decode(payload, [item1.id, item2.id])
    assert report.ok and report.checksum_ok
    assert len(decoded) == 2

    # Tamper with item2 text without updating its sha1 attribute
    tampered = payload.replace("Original beta text.", "Modified beta text!")
    with pytest.raises(DelimiterIntegrityError) as exc_info:
        codec.decode(tampered, [item1.id, item2.id], strict=True)

    err_report = exc_info.value.details["integrity"]
    assert err_report["checksum_ok"] is False
    assert any(item2.id in note and "checksum_mismatch" in note for note in err_report["notes"])

    # In diagnostic mode (strict=False), returns report without raising
    _, diag_report = codec.decode(tampered, [item1.id, item2.id], strict=False)
    assert diag_report.checksum_ok is False
    assert any(item2.id in note for note in diag_report.notes)


def test_decode_handles_crlf_fences_prose_and_reordering() -> None:
    i1 = RefineItem(id=new_id("item"), text="Alpha sentence.")
    i2 = RefineItem(id=new_id("item"), text="Beta sentence.")
    codec = WireCodec(DelimiterSpec(), format=WireFormat.XML_TAGS)

    # Reordered items wrapped in prose + markdown fence + CRLF line endings
    noisy_payload = (
        "Sure! Here is the refined output:\r\n"
        "```xml\r\n"
        f'<AESP_ITEM id="{i2.id}">Beta sentence refined.</AESP_ITEM>\r\n'
        f'<AESP_ITEM id="{i1.id}">Alpha sentence refined.</AESP_ITEM>\r\n'
        "```\r\n"
        "Let me know if you need further edits.\r\n"
    )

    decoded, report = codec.decode(noisy_payload, [i1.id, i2.id])
    assert report.ok
    assert report.order_ok is False
    # Decoded list is normalized back to expected_ids order
    assert [d.id for d in decoded] == [i1.id, i2.id]
    assert decoded[0].refined_text == "Alpha sentence refined."
    assert decoded[1].refined_text == "Beta sentence refined."


def test_json_array_survives_surrounding_prose_with_brackets() -> None:
    i1 = RefineItem(id=new_id("item"), text=" JSON item [1] with brackets and \"quotes\".")
    i2 = RefineItem(id=new_id("item"), text="Second JSON item </AESP_ITEM>.")
    codec = WireCodec(DelimiterSpec(), format=WireFormat.JSON_ARRAY)
    payload, _ = codec.encode([i1, i2])

    wrapped = f"Here is the array you requested:\n```json\n{payload}\n```\nDone!"
    decoded, report = codec.decode(wrapped, [i1.id, i2.id])
    assert report.ok
    assert [d.refined_text for d in decoded] == [i1.text, i2.text]


def test_encode_rejects_duplicate_ids_and_invalid_format() -> None:
    dup_id = new_id("item")
    codec = WireCodec(DelimiterSpec())
    with pytest.raises(ValidationError):
        codec.encode([RefineItem(id=dup_id, text="a"), RefineItem(id=dup_id, text="b")])

    with pytest.raises(UnsupportedCapabilityError):
        WireCodec(DelimiterSpec(), format="nonexistent_format")
