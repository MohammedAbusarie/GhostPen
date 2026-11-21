"""Batching layer: wire delimiter codec, FFD batch planner, and corruption-tolerant reassembly."""

from __future__ import annotations

from aesp.batch.planner import (
    BatchPlanner,
    PlannerOptions,
    count_words,
    format_part_instructions,
    parse_part_instructions,
    split_sentences_local,
)
from aesp.batch.reassembly import (
    ReassembledBatch,
    Reassembler,
    deduplicate_overlap,
)
from aesp.batch.wire import (
    DEFAULT_ESCAPE_GLYPH,
    WireCodec,
    compute_item_checksum,
    escape_delimiters,
    unescape_delimiters,
)

__all__ = [
    "BatchPlanner",
    "DEFAULT_ESCAPE_GLYPH",
    "PlannerOptions",
    "ReassembledBatch",
    "Reassembler",
    "WireCodec",
    "compute_item_checksum",
    "count_words",
    "deduplicate_overlap",
    "escape_delimiters",
    "format_part_instructions",
    "parse_part_instructions",
    "split_sentences_local",
    "unescape_delimiters",
]
