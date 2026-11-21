import json, pathlib
p = pathlib.Path(".recon/browser-runner/.recon/browser/live/record-2026-11-21T18-00-33-172Z.jsonl")
recs = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
for r in recs:
    body = r.get("responseDecoded") or {}
    if r["url"].endswith("/api/scan"):
        sents = body.get("sentences") or []
        scores = [(s.get("id"), s.get("score")) for s in sents]
        print("SCAN normal_score:", body.get("normal_score"), "| n:", len(sents))
        print("   scores:", scores)
        print("   sample sentence:", (sents[0].get("sentence") or "")[:90] if sents else None)
    if r["url"].endswith("/api/humanize"):
        sents = body.get("sentences") or []
        alts = sum(len(s.get("alternatives") or []) for s in sents)
        print("HUMANIZE n:", len(sents), "alternatives:", alts, "| usage:", (body.get("usage") or {}).get("humanize"))
        if sents:
            first = sents[0]
            print("   orig:", (first.get("original") or "")[:70])
            print("   alt0:", ((first.get("alternatives") or [{}])[0].get("sentence") or "")[:90])
