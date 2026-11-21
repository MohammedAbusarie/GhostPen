import json

d = json.load(open("fixtures/paper_a_highlights.json", encoding="utf-8"))
ps = d["passages"]
print("passages:", len(ps), "words:", sum(p["words"] for p in ps))
for i in (0, 7, 15, 23):
    p = ps[i]
    print(f"\n--- #{p['order']} page {p['page']} words {p['words']} lines {p['line_count']}")
    print("CTX-B:", (p["context_before"] or "")[-170:])
    print("TEXT :", p["text"][:400])
    print("CTX-A:", (p["context_after"] or "")[:170])
