"""Group filled drawing rects by colour and sample the text they cover."""
import collections
import sys

import pymupdf

path = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\Mohammed\Downloads\paper_a_v5_humanized_opus.pdf"
doc = pymupdf.open(path)

groups = collections.defaultdict(lambda: {"count": 0, "heights": [], "samples": [], "pages": set()})

for pno in range(doc.page_count):
    page = doc[pno]
    words = page.get_text("words")  # x0,y0,x1,y1,word,block,line,wordno
    for dr in page.get_drawings():
        fill = dr.get("fill")
        rect = dr["rect"]
        if fill is None or rect.is_empty:
            continue
        if rect.width < 4 or rect.height < 3 or rect.height > 40:
            continue
        key = tuple(round(c, 2) for c in fill)
        g = groups[key]
        g["count"] += 1
        g["heights"].append(round(rect.height, 1))
        g["pages"].add(pno + 1)
        if len(g["samples"]) < 3:
            txt = " ".join(
                w[4] for w in words
                if pymupdf.Rect(w[:4]).intersects(rect) and pymupdf.Rect(w[:4]).intersect(rect).get_area() > 0.4 * pymupdf.Rect(w[:4]).get_area()
            )
            if txt:
                g["samples"].append((pno + 1, round(rect.width, 1), round(rect.height, 1), txt[:90]))

rows = sorted(groups.items(), key=lambda kv: -kv[1]["count"])
for key, g in rows[:14]:
    print(f"fill={key} n={g['count']} pages={sorted(g['pages'])[:8]} heights={collections.Counter(g['heights']).most_common(3)}")
    for s in g["samples"]:
        print("    ", s)
