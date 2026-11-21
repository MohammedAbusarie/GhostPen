"""Probe a Turnitin-style report PDF: annotate types/colors and drawing fill colors."""
import collections
import sys

import pymupdf

path = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\Mohammed\Downloads\paper_a_v5_humanized_opus.pdf"
doc = pymupdf.open(path)
print("pages:", doc.page_count, "| metadata:", doc.metadata.get("producer"), doc.metadata.get("creator"))

ann_types = collections.Counter()
ann_colors = collections.Counter()
draw_fills = collections.Counter()
span_flags = collections.Counter()

for pno in range(doc.page_count):
    page = doc[pno]
    for a in page.annots(types=None) or []:
        info = a.info
        ann_types[info.get("type")[1] if isinstance(info.get("type"), tuple) else str(info.get("type"))] += 1
        ann_colors[str(info.get("stroke")) + "/" + str(info.get("fill"))] += 1
        if pno < 6:
            print(f"[ann] p{pno+1} {info.get('type')} rect={tuple(round(v,1) for v in a.rect)} "
                  f"stroke={info.get('stroke')} fill={info.get('fill')} content={ (info.get('content') or '')[:60]!r} "
                  f"subj={info.get('subject')!r}")
    d = page.get_drawings()
    for dr in d:
        f = dr.get("fill")
        if f:
            draw_fills[tuple(round(c, 3) for c in f)] += 1
    td = page.get_text("dict")
    for blk in td.get("blocks", []):
        for line in blk.get("lines", []):
            for sp in line.get("spans", []):
                span_flags[(sp["color"], sp["size"])] += 1

print("annotation types:", dict(ann_types))
print("annotation colors:", dict(ann_colors))
print("drawing fills (opacity independent):", dict(draw_fills))
print("top span colors:", span_flags.most_common(8))
