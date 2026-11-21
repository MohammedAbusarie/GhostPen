"""Collision-resistant delimiter protocol for AESP batches (SPEC-00 CT-09, CT-10, CT-11).

Supports four wire formats:
- ``xml_tags``: ``<AESP_ITEM id="...">...</AESP_ITEM>`` (with optional ``sha1="..."`` checksum)
- ``tagged_numeric``: ``[[ITEM:1 id="..."]]...[[/ITEM:1]]``
- ``json_array``: JSON array of ``{"id": "...", "text": "..."}`` objects
- ``opaque_uuid``: bare ``<id>::<text>`` lines (newlines inside text encoded as ``\\n``)

All formats escape literal delimiter-like sequences in source text by replacing ``<`` or ``[[`` or ``::``
markers with the escape glyph (default ``‹``), recording exact escape counts per item, and un-escaping
upon decode.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence

from aesp.core.errors import DelimiterIntegrityError, UnsupportedCapabilityError, ValidationError
from aesp.core.models import (
    DelimiterSpec,
    IntegrityReport,
    RefineItem,
    RefineItemResult,
    WireFormat,
    WireSpec,
)

DEFAULT_ESCAPE_GLYPH = "‹"

# Matches `<` followed by `/` or letter/underscore/!/? (any XML/HTML-like tag start)
_TAG_LIKE_LT_RE = re.compile(r"<(?=[/A-Za-z_!?])")
# Matches `[[` followed by `/` or `ITEM` (tagged numeric delimiter lookalike)
_TAGGED_NUM_LOOKALIKE_RE = re.compile(r"\[\[(?=/|ITEM\b)", re.IGNORECASE)
# Matches line-Initial or inline id-like `::` delimiter lookalike in opaque_uuid
_OPAQUE_LOOKALIKE_RE = re.compile(r"::")

_FENCE_STRIP_RE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def compute_item_checksum(text: str) -> str:
    """Return the 8-hex-char SHA-1 checksum of normalised text.

    Normalisation converts CRLF to LF and strips leading/trailing whitespace.

    Failure modes:
        Pure function; never raises on valid ``str`` input.
    """
    normalised = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha1(normalised.encode("utf-8")).hexdigest()[:8]


def escape_delimiters(
    text: str,
    escape_glyph: str = DEFAULT_ESCAPE_GLYPH,
) -> tuple[str, int]:
    """Escape delimiter-like sequences in ``text`` using ``escape_glyph``.

    Replaces any ``<`` that begins a tag-like sequence (e.g. ``</AESP_ITEM>``, ``<AESP_BATCH>``)
    and any ``[[ITEM`` / ``[[/ITEM`` prefix with ``escape_glyph`` so source text cannot break
    framing in any wire format. Also doubles any pre-existing ``escape_glyph`` before a tag-like
    character so un-escaping is lossless.

    Failure modes:
        Raises :class:`ValidationError` if ``escape_glyph`` is empty.
    """
    if not escape_glyph:
        raise ValidationError("escape_glyph must not be empty")

    count = 0

    # 1. Escape `<` that begins a tag-like sequence (`<A...`, `</...`, `<!...`, `<?...`)
    def _replace_lt(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return escape_glyph

    escaped = _TAG_LIKE_LT_RE.sub(_replace_lt, text)

    # 2. Escape `[[` that starts `[[ITEM` or `[[/ITEM`
    def _replace_brackets(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{escape_glyph}{escape_glyph}"

    escaped = _TAGGED_NUM_LOOKALIKE_RE.sub(_replace_brackets, escaped)
    return escaped, count


def unescape_delimiters(
    text: str,
    escape_glyph: str = DEFAULT_ESCAPE_GLYPH,
) -> tuple[str, int]:
    """Reverse :func:`escape_delimiters`, restoring original ``<`` and ``[[`` sequences.

    Failure modes:
        Pure function; never raises on valid ``str`` input.
    """
    if not escape_glyph or escape_glyph not in text:
        return text, 0

    count = 0
    g_esc = re.escape(escape_glyph)

    # Reverse `‹‹` before `/ITEM` or `ITEM`
    bracket_re = re.compile(f"{g_esc}{g_esc}(?=/|ITEM\\b)", re.IGNORECASE)

    def _restore_brackets(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "[["

    restored = bracket_re.sub(_restore_brackets, text)

    # Reverse `‹` before `[/A-Za-z_!?]`
    lt_re = re.compile(f"{g_esc}(?=[/A-Za-z_!?])")

    def _restore_lt(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "<"

    restored = lt_re.sub(_restore_lt, restored)
    return restored, count


class WireCodec:
    """Encoder and label-driven decoder for batch refinement payloads (SPEC-00 CT-08..CT-11).

    Failure modes:
        - :meth:`encode` raises :class:`UnsupportedCapabilityError` if the format is unsupported,
          or :class:`ValidationError` if duplicate item IDs are provided.
        - :meth:`decode` raises :class:`DelimiterIntegrityError` when ``strict=True`` and the
          decoded payload fails any integrity check (missing, duplicated, unexpected, empty,
          truncated/unbalanced frames, or checksum mismatch). When ``strict=False``, it returns
          the partial results and the populated :class:`IntegrityReport`.
    """

    def __init__(
        self,
        spec: DelimiterSpec | None = None,
        salt: str | None = None,
        format: WireFormat | str = WireFormat.XML_TAGS,
        *,
        with_checksums: bool = False,
        escape_glyph: str = DEFAULT_ESCAPE_GLYPH,
        batch_id: str = "bat_default",
    ) -> None:
        self.spec = spec or DelimiterSpec()
        self.salt = salt or ""
        try:
            self.format = WireFormat(format) if not isinstance(format, WireFormat) else format
        except ValueError as exc:
            raise UnsupportedCapabilityError(
                f"Unsupported wire format: {format!r}",
                wire_format=str(format),
            ) from exc
        if self.format is WireFormat.CUSTOM and not (self.spec.item_open and self.spec.item_close):
            raise UnsupportedCapabilityError(
                "Custom wire format requires item_open and item_close in DelimiterSpec",
                wire_format=str(self.format),
            )
        self.with_checksums = with_checksums
        self.escape_glyph = escape_glyph
        self.batch_id = batch_id

    def to_wire_spec(self, escaped_items: Mapping[str, int] | None = None) -> WireSpec:
        """Build a :class:`WireSpec` snapshot for audit and replay.

        Failure modes:
            Does not raise.
        """
        return WireSpec(
            format=self.format,
            batch_tag=self.spec.batch_open,
            item_open=self.spec.item_open,
            item_close=self.spec.item_close,
            salt=self.salt,
            escaped_items=dict(escaped_items or {}),
        )

    def _salted_tag_name(self, base: str) -> str:
        if not self.salt:
            return base
        return f"{base}_{self.salt}"

    def encode(self, items: Sequence[RefineItem]) -> tuple[str, dict[str, int]]:
        """Encode ``items`` into a wire payload string and return ``(payload, escaped_counts)``.

        Failure modes:
            Raises :class:`ValidationError` if ``items`` contains duplicate item IDs.
            Raises :class:`UnsupportedCapabilityError` if ``self.format`` is unsupported.
        """
        seen_ids: set[str] = set()
        for item in items:
            if item.id in seen_ids:
                raise ValidationError(
                    f"Duplicate item id in encode: {item.id!r}",
                    issues=[{"id": item.id, "reason": "duplicate_id"}],
                )
            seen_ids.add(item.id)

        escaped_counts: dict[str, int] = {}
        escaped_texts: list[tuple[RefineItem, str, str]] = []
        for item in items:
            esc_text, count = escape_delimiters(item.text, self.escape_glyph)
            escaped_counts[item.id] = count
            chk = compute_item_checksum(item.text) if self.with_checksums else ""
            escaped_texts.append((item, esc_text, chk))

        if self.format in (WireFormat.XML_TAGS, WireFormat.CUSTOM):
            return self._encode_xml(escaped_texts), escaped_counts
        if self.format is WireFormat.TAGGED_NUMERIC:
            return self._encode_tagged_numeric(escaped_texts), escaped_counts
        if self.format is WireFormat.JSON_ARRAY:
            return self._encode_json_array(escaped_texts), escaped_counts
        if self.format is WireFormat.OPAQUE_UUID:
            return self._encode_opaque_uuid(escaped_texts), escaped_counts

        raise UnsupportedCapabilityError(
            f"Unsupported wire format: {self.format!r}",
            wire_format=str(self.format),
        )

    def _encode_xml(self, prepared: list[tuple[RefineItem, str, str]]) -> str:
        lines: list[str] = []
        batch_open = self.spec.batch_open
        batch_close = self.spec.batch_close
        item_open_tpl = self.spec.item_open
        item_close_tpl = self.spec.item_close

        if self.salt:
            batch_open = batch_open.replace("AESP_BATCH", f"AESP_BATCH_{self.salt}")
            batch_close = batch_close.replace("AESP_BATCH", f"AESP_BATCH_{self.salt}")
            item_open_tpl = item_open_tpl.replace("AESP_ITEM", f"AESP_ITEM_{self.salt}")
            item_close_tpl = item_close_tpl.replace("AESP_ITEM", f"AESP_ITEM_{self.salt}")

        if batch_open:
            lines.append(
                batch_open.replace("{id}", self.batch_id).replace("{n}", str(len(prepared)))
            )

        for item, esc_text, chk in prepared:
            open_tag = item_open_tpl.replace("{id}", item.id)
            if chk and open_tag.endswith(">"):
                open_tag = f'{open_tag[:-1]} sha1="{chk}">'
            close_tag = item_close_tpl.replace("{id}", item.id)
            lines.append(f"{open_tag}{esc_text}{close_tag}")

        if batch_close:
            lines.append(batch_close.replace("{id}", self.batch_id))

        return "\n".join(lines)

    def _encode_tagged_numeric(self, prepared: list[tuple[RefineItem, str, str]]) -> str:
        lines: list[str] = []
        tag = self._salted_tag_name("ITEM")
        for idx, (item, esc_text, chk) in enumerate(prepared, start=1):
            attrs = f' id="{item.id}"'
            if chk:
                attrs += f' sha1="{chk}"'
            lines.append(f"[[{tag}:{idx}{attrs}]]{esc_text}[[/{tag}:{idx}]]")
        return "\n".join(lines)

    def _encode_json_array(self, prepared: list[tuple[RefineItem, str, str]]) -> str:
        arr: list[dict[str, str]] = []
        for item, esc_text, chk in prepared:
            entry: dict[str, str] = {"id": item.id, "text": esc_text}
            if chk:
                entry["sha1"] = chk
            arr.append(entry)
        return json.dumps(arr, ensure_ascii=False, indent=2)

    def _encode_opaque_uuid(self, prepared: list[tuple[RefineItem, str, str]]) -> str:
        lines: list[str] = []
        for item, esc_text, chk in prepared:
            # Collapse literal newlines to \n escape so each item occupies one logical record,
            # and escape any literal `::` inside the text so splitting on `::` is unambiguous.
            single_line = (
                esc_text.replace("\\", "\\\\")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
                .replace("\n", "\\n")
                .replace("::", f"{self.escape_glyph}:")
            )
            header = f"{item.id}@{chk}" if chk else item.id
            lines.append(f"{header}::{single_line}")
        return "\n".join(lines)

    def decode(
        self,
        payload: str,
        expected_ids: Sequence[str],
        *,
        strict: bool = True,
    ) -> tuple[list[RefineItemResult], IntegrityReport]:
        """Decode ``payload`` against ``expected_ids`` and verify framing integrity.

        Accepts reordering, whitespace noise, markdown code fences, stray prose before/after
        the payload, and both ``\\n`` and ``\\r\\n`` line endings.

        Never guesses: duplicated IDs, unknown IDs, missing IDs, empty text, checksum mismatches,
        and unbalanced/truncated frames are recorded in :class:`IntegrityReport` and raise
        :class:`DelimiterIntegrityError` when ``strict=True``.

        Failure modes:
            Raises :class:`DelimiterIntegrityError` if ``strict=True`` and integrity is not clean.
        """
        norm_payload = payload.replace("\r\n", "\n").replace("\r", "\n")
        expected_list = list(expected_ids)
        expected_set = set(expected_list)

        if self.format in (WireFormat.XML_TAGS, WireFormat.CUSTOM):
            raw_entries, notes, unbalanced = self._parse_xml(norm_payload)
        elif self.format is WireFormat.TAGGED_NUMERIC:
            raw_entries, notes, unbalanced = self._parse_tagged_numeric(norm_payload, expected_list)
        elif self.format is WireFormat.JSON_ARRAY:
            raw_entries, notes, unbalanced = self._parse_json_array(norm_payload)
        elif self.format is WireFormat.OPAQUE_UUID:
            raw_entries, notes, unbalanced = self._parse_opaque_uuid(norm_payload, expected_list)
        else:
            raise UnsupportedCapabilityError(
                f"Unsupported wire format: {self.format!r}",
                wire_format=str(self.format),
            )

        results: list[RefineItemResult] = []
        seen_order: list[str] = []
        counts: dict[str, int] = {}
        unexpected: list[str] = []
        empty_ids: list[str] = []
        bad_checksum_ids: list[str] = []

        for item_id, raw_text, chk, span in raw_entries:
            unescaped, _ = unescape_delimiters(raw_text, self.escape_glyph)
            if item_id not in expected_set:
                if item_id not in unexpected:
                    unexpected.append(item_id)
                continue

            counts[item_id] = counts.get(item_id, 0) + 1
            if counts[item_id] == 1:
                seen_order.append(item_id)

            if not unescaped.strip():
                if item_id not in empty_ids:
                    empty_ids.append(item_id)
                notes.append(f"empty_text:{item_id}")

            if self.with_checksums:
                if not chk:
                    if item_id not in bad_checksum_ids:
                        bad_checksum_ids.append(item_id)
                    notes.append(f"checksum_missing:{item_id}")
                else:
                    actual_chk = compute_item_checksum(unescaped)
                    if actual_chk != chk.lower():
                        if item_id not in bad_checksum_ids:
                            bad_checksum_ids.append(item_id)
                        notes.append(f"checksum_mismatch:{item_id}:expected={chk}:actual={actual_chk}")

            if counts[item_id] == 1 and unescaped.strip():
                results.append(
                    RefineItemResult(
                        id=item_id,
                        refined_text=unescaped,
                        raw_span=span,
                    )
                )

        duplicated = [iid for iid in expected_list if counts.get(iid, 0) > 1]
        for iid, cnt in counts.items():
            if cnt > 1 and iid not in duplicated:
                duplicated.append(iid)

        recovered_set = {r.id for r in results}
        missing = [iid for iid in expected_list if iid not in recovered_set]

        # Check whether seen items appeared in the exact relative order of expected_ids
        expected_present = [iid for iid in expected_list if iid in seen_order]
        order_ok = seen_order == expected_present

        # Restore expected_ids order in the returned results list (label-driven re-ordering)
        result_by_id = {r.id: r for r in results}
        ordered_results = [result_by_id[iid] for iid in expected_list if iid in result_by_id]

        checksum_ok = len(bad_checksum_ids) == 0

        if unbalanced:
            notes.append("unbalanced_or_truncated_frame")

        report = IntegrityReport(
            expected=len(expected_list),
            recovered=len(ordered_results),
            missing=missing,
            duplicated=duplicated,
            unexpected=unexpected,
            order_ok=order_ok,
            checksum_ok=checksum_ok,
            strategy="structural",
            notes=notes,
        )

        failed = (
            not report.ok
            or not report.checksum_ok
            or unbalanced
            or bool(empty_ids)
        )
        if strict and failed:
            raise DelimiterIntegrityError(
                "Wire payload failed delimiter integrity verification",
                report=report.model_dump(),
            )

        return ordered_results, report

    # ----------------------------------------------------------------------------------
    # Format-specific parsers
    # ----------------------------------------------------------------------------------

    def _parse_xml(
        self, payload: str
    ) -> tuple[list[tuple[str, str, str | None, tuple[int, int]]], list[str], bool]:
        notes: list[str] = []
        unbalanced = False
        tag_base = f"AESP_ITEM_{self.salt}" if self.salt else "AESP_ITEM"

        # If custom spec defines a different tag name, extract it
        m_custom = re.match(r"<\s*([A-Za-z0-9_:-]+)", self.spec.item_open)
        if m_custom and m_custom.group(1) != "AESP_ITEM":
            tag_base = f"{m_custom.group(1)}_{self.salt}" if self.salt else m_custom.group(1)

        open_re = re.compile(
            rf"<\s*{re.escape(tag_base)}\b([^>]*)>",
            re.IGNORECASE,
        )
        close_re = re.compile(
            rf"</\s*{re.escape(tag_base)}\s*>",
            re.IGNORECASE,
        )
        id_attr_re = re.compile(r'\bid\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
        sha_attr_re = re.compile(r'\bsha1\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)

        open_matches = list(open_re.finditer(payload))
        close_matches = list(close_re.finditer(payload))

        if len(open_matches) != len(close_matches):
            unbalanced = True
            notes.append(
                f"tag_count_mismatch:open={len(open_matches)}:close={len(close_matches)}"
            )

        entries: list[tuple[str, str, str | None, tuple[int, int]]] = []
        cursor = 0
        for om in open_matches:
            if om.start() < cursor:
                unbalanced = True
                notes.append("overlapping_open_tag")
                continue
            attrs = om.group(1)
            id_m = id_attr_re.search(attrs)
            if not id_m:
                unbalanced = True
                notes.append("open_tag_missing_id")
                continue
            item_id = id_m.group(1)
            sha_m = sha_attr_re.search(attrs)
            chk = sha_m.group(1) if sha_m else None

            content_start = om.end()
            cm = close_re.search(payload, content_start)
            next_om = open_re.search(payload, content_start)
            if cm is None or (next_om is not None and next_om.start() < cm.start()):
                unbalanced = True
                notes.append(f"unclosed_item:{item_id}")
                continue

            content_end = cm.start()
            raw_text = payload[content_start:content_end]
            entries.append((item_id, raw_text, chk, (content_start, content_end)))
            cursor = cm.end()

        if not open_matches and payload.strip():
            unbalanced = True
            notes.append("no_xml_item_tags_found")

        return entries, notes, unbalanced

    def _parse_tagged_numeric(
        self, payload: str, expected_ids: Sequence[str]
    ) -> tuple[list[tuple[str, str, str | None, tuple[int, int]]], list[str], bool]:
        notes: list[str] = []
        unbalanced = False
        tag = self._salted_tag_name("ITEM")

        open_re = re.compile(
            rf"\[\[\s*{re.escape(tag)}\s*:\s*(\d+)([^\]]*)\]\]",
            re.IGNORECASE,
        )
        close_any_re = re.compile(
            rf"\[\[\s*/\s*{re.escape(tag)}\s*:\s*(\d+)\s*\]\]",
            re.IGNORECASE,
        )
        id_attr_re = re.compile(r'\bid\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
        sha_attr_re = re.compile(r'\bsha1\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)

        open_matches = list(open_re.finditer(payload))
        close_matches = list(close_any_re.finditer(payload))

        if len(open_matches) != len(close_matches):
            unbalanced = True
            notes.append(
                f"numeric_tag_count_mismatch:open={len(open_matches)}:close={len(close_matches)}"
            )

        entries: list[tuple[str, str, str | None, tuple[int, int]]] = []
        cursor = 0
        for om in open_matches:
            if om.start() < cursor:
                unbalanced = True
                notes.append("overlapping_numeric_tag")
                continue
            num_str = om.group(1)
            attrs = om.group(2) or ""
            id_m = id_attr_re.search(attrs)
            if id_m:
                item_id = id_m.group(1)
            else:
                idx = int(num_str) - 1
                item_id = expected_ids[idx] if 0 <= idx < len(expected_ids) else f"unknown_{num_str}"

            sha_m = sha_attr_re.search(attrs)
            chk = sha_m.group(1) if sha_m else None

            content_start = om.end()
            close_specific_re = re.compile(
                rf"\[\[\s*/\s*{re.escape(tag)}\s*:\s*{re.escape(num_str)}\s*\]\]",
                re.IGNORECASE,
            )
            cm = close_specific_re.search(payload, content_start)
            next_om = open_re.search(payload, content_start)
            if cm is None or (next_om is not None and next_om.start() < cm.start()):
                unbalanced = True
                notes.append(f"unclosed_numeric_item:{item_id}")
                continue

            content_end = cm.start()
            raw_text = payload[content_start:content_end]
            entries.append((item_id, raw_text, chk, (content_start, content_end)))
            cursor = cm.end()

        if not open_matches and payload.strip():
            unbalanced = True
            notes.append("no_numeric_tags_found")

        return entries, notes, unbalanced

    def _parse_json_array(
        self, payload: str
    ) -> tuple[list[tuple[str, str, str | None, tuple[int, int]]], list[str], bool]:
        notes: list[str] = []
        unbalanced = False

        extracted = self._extract_first_balanced_json_array(payload)
        if extracted is None:
            return [], ["no_balanced_json_array_found"], True

        json_str, array_offset = extracted
        try:
            parsed = json.loads(json_str)
        except json.JSONDecodeError as exc:
            return [], [f"json_decode_error:{exc.msg}"], True

        if not isinstance(parsed, list):
            return [], ["json_root_not_array"], True

        entries: list[tuple[str, str, str | None, tuple[int, int]]] = []
        for idx, obj in enumerate(parsed):
            if not isinstance(obj, dict):
                unbalanced = True
                notes.append(f"json_element_not_object:{idx}")
                continue
            raw_id = obj.get("id")
            raw_text = obj.get("text")
            if not isinstance(raw_id, str) or not raw_id.strip():
                unbalanced = True
                notes.append(f"json_element_missing_id:{idx}")
                continue
            if not isinstance(raw_text, str):
                unbalanced = True
                notes.append(f"json_element_missing_text:{raw_id}")
                continue
            chk = obj.get("sha1") if isinstance(obj.get("sha1"), str) else None
            entries.append(
                (raw_id, raw_text, chk, (array_offset, array_offset + len(json_str)))
            )

        return entries, notes, unbalanced

    @staticmethod
    def _extract_first_balanced_json_array(text: str) -> tuple[str, int] | None:
        """Extract the first balanced top-level JSON array ``[...]`` from ``text``.

        Survives prose prefixes/suffixes and markdown ```` ```json ... ``` ```` code fences.
        """
        start = -1
        depth = 0
        in_string = False
        escape = False

        for i, ch in enumerate(text):
            if start == -1:
                if ch == "[":
                    start = i
                    depth = 1
                continue

            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue

            if ch == '"':
                in_string = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1], start

        return None

    def _parse_opaque_uuid(
        self, payload: str, expected_ids: Sequence[str]
    ) -> tuple[list[tuple[str, str, str | None, tuple[int, int]]], list[str], bool]:
        notes: list[str] = []
        unbalanced = False

        # Strip optional outer markdown code fence
        stripped = payload.strip()
        fence_m = _FENCE_STRIP_RE.match(stripped)
        working = fence_m.group(1) if fence_m else payload

        # Bare `<id>::<text>` or `<id>@<sha1>::<text>` lines.
        # IDs are typically `<prefix>_<26-char ULID>` or bare 26-char ULIDs or test IDs.
        line_re = re.compile(
            r"^([A-Za-z0-9_]{3,40})(?:@([0-9a-fA-F]{8}))?::(.*)$"
        )

        entries: list[tuple[str, str, str | None, tuple[int, int]]] = []
        offset = 0
        for line in working.split("\n"):
            line_start = offset
            line_end = offset + len(line)
            offset = line_end + 1
            s_line = line.strip()
            if not s_line or s_line.startswith("```"):
                continue
            m = line_re.match(s_line)
            if not m:
                # Could be stray prose before/after payload, or a truncated line if it starts with an expected id
                for exp_id in expected_ids:
                    if s_line.startswith(exp_id) and "::" not in s_line:
                        unbalanced = True
                        notes.append(f"truncated_opaque_line:{exp_id}")
                continue
            item_id = m.group(1)
            chk = m.group(2)
            raw_val = m.group(3)
            # Restore escaped `::` and `\n`
            restored = (
                raw_val.replace(f"{self.escape_glyph}:", "::")
                .replace("\\n", "\n")
                .replace("\\\\", "\\")
            )
            entries.append((item_id, restored, chk, (line_start, line_end)))

        if not entries and payload.strip():
            unbalanced = True
            notes.append("no_opaque_uuid_lines_found")

        return entries, notes, unbalanced
