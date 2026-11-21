"""Passage → segment splitting with stable character offsets.

Segments are the unit of evaluation and of selective reruns: a passage is refined as a whole, but
each sentence inside it can carry its own status. Offsets are computed against the passage text so
an edit can always be mapped back to a printable coordinate.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from aesp.core.ids import new_id
from aesp.core.models import Segment, SegmentStatus

_SENT_END = re.compile(r"(?<=[.!?])[\"'\)\]]?\s+")
_ABBREV = re.compile(
    r"(?:\b(?:e\.g|i\.e|et al|Fig|Figs|Eq|Eqs|vs|cf|Sec|Secs|resp|No|Nos|Dr|Prof|St|Ref|Refs|"
    r"approx|min|max|Tab)\.)$"
)


def split_with_offsets(text: str, min_chars: int = 15) -> list[tuple[str, int, int]]:
    """Split ``text`` into ``(sentence, start, end)`` triples, merging tiny fragments forward."""
    if not text.strip():
        return []
    pieces: list[tuple[str, int, int]] = []
    cursor = 0
    for match in _SENT_END.finditer(text):
        end = match.end()
        chunk = text[cursor:end]
        if not chunk.strip():
            cursor = end
            continue
        leading = len(chunk) - len(chunk.lstrip())
        trailing = len(chunk) - len(chunk.rstrip())
        start = cursor + leading
        stop = end - trailing
        # Protect abbreviations: "et al." must not terminate a sentence.
        if _ABBREV.search(text[max(0, stop - 12) : stop]):
            continue
        pieces.append((text[start:stop], start, stop))
        cursor = end
    if cursor < len(text):
        tail = text[cursor:]
        if tail.strip():
            start = cursor + (len(tail) - len(tail.lstrip()))
            pieces.append((text[start:].rstrip(), start, len(text.rstrip())))

    merged: list[tuple[str, int, int]] = []
    for sent, start, stop in pieces:
        if merged and len(merged[-1][0]) < min_chars:
            prev_text, prev_start, _ = merged[-1]
            merged[-1] = (text[prev_start:stop].strip(), prev_start, stop)
        else:
            merged.append((sent, start, stop))
    return merged


def segments_for_passage(passage_id: str, text: str, min_chars: int = 15) -> list[Segment]:
    """Return one :class:`Segment` per sentence, ordered, with character offsets."""
    out: list[Segment] = []
    for order, (sent, start, stop) in enumerate(split_with_offsets(text, min_chars)):
        out.append(
            Segment(
                id=new_id("segment"),
                passage_id=passage_id,
                order=order,
                text=sent,
                char_span=(start, stop),
                status=SegmentStatus.PENDING,
            )
        )
    if not out and text.strip():
        out.append(
            Segment(
                id=new_id("segment"),
                passage_id=passage_id,
                order=0,
                text=text.strip(),
                char_span=(0, len(text)),
                status=SegmentStatus.PENDING,
            )
        )
    return out


def word_count(text: str) -> int:
    """Whitespace word count, the unit providers bill in."""
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def map_offsets(segments: Sequence[Segment], sentence_text: str, sentence_index: int) -> int:
    """Locate the splice point at the end of ``sentence_index`` inside the concatenated text.

    Providers return prose, not offsets; this maps the n-th returned sentence back onto the
    original passage so a rerun can replace exactly one sentence.
    """
    cursor = 0
    for seg in segments[: sentence_index + 1]:
        cursor = seg.char_span[1]
    _ = sentence_text
    return cursor
