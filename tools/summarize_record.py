"""Summarise the recorded humanize/scan contract: keys, sentence shape, usage shape."""

from __future__ import annotations

import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

humanize = [r for r in records if r["url"].endswith("/api/humanize")]
scan = [r for r in records if r["url"].endswith("/api/scan")]
print(f"records={len(records)} humanize={len(humanize)} scan={len(scan)}")


def shape(value, depth=0):
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in list(value.items())[:12]}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    return type(value).__name__


for label, group in (("HUMANIZE", humanize), ("SCAN", scan)):
    if not group:
        continue
    rec = group[0]
    print(f"\n===== {label} request =====")
    print(json.dumps(rec.get("requestDecoded"), indent=2)[:800])
    body = rec.get("responseDecoded") or {}
    print(f"----- {label} response shape -----")
    print(json.dumps(shape(body), indent=2)[:1500])
    sents = body.get("sentences") or []
    print(f"sentences: {len(sents)}")
    if sents:
        print("first sentence object:", json.dumps(sents[0], ensure_ascii=False)[:600])
        print("last sentence object :", json.dumps(sents[-1], ensure_ascii=False)[:400])
        joined = " ".join(str(s.get("sentence") or s.get("text") or "") for s in sents)
        print("joined text head:", joined[:300])
    print("usage:", json.dumps(body.get("usage"), indent=2)[:600])
    print("status:", body.get("requestStatus"), "| parent:", body.get("parentRequestId"))
