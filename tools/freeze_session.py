"""Freeze the recorded session into fixtures + refresh the provider row's response contract."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
records = [
    json.loads(line)
    for line in (ROOT / ".recon/browser-runner/.recon/browser/live/record-2026-11-21T18-00-33-172Z.jsonl")
    .read_text(encoding="utf-8")
    .splitlines()
    if line.strip()
]

human = next(r for r in records if r["url"].endswith("/api/humanize") and r.get("responseDecoded"))
scan = next(r for r in records if r["url"].endswith("/api/scan") and r.get("responseDecoded"))

(ROOT / "fixtures/sw_humanize_request.json").write_text(
    json.dumps(human["requestDecoded"], indent=2, ensure_ascii=False), encoding="utf-8"
)
(ROOT / "fixtures/sw_humanize_response.json").write_text(
    json.dumps(human["responseDecoded"], indent=2, ensure_ascii=False), encoding="utf-8"
)
(ROOT / "fixtures/sw_scan_request.json").write_text(
    json.dumps(scan["requestDecoded"], indent=2, ensure_ascii=False), encoding="utf-8"
)
(ROOT / "fixtures/sw_scan_response.json").write_text(
    json.dumps(scan["responseDecoded"], indent=2, ensure_ascii=False), encoding="utf-8"
)

print("frozen:")
for name in ("sw_humanize_request", "sw_humanize_response", "sw_scan_request", "sw_scan_response"):
    path = ROOT / "fixtures" / f"{name}.json"
    print(f"  {path.name}: {path.stat().st_size} bytes")
print("humanize sentences:", len(human["responseDecoded"].get("sentences", [])))
print("scan sentences:", len(scan["responseDecoded"].get("sentences", [])))
