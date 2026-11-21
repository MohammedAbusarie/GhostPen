"""Freeze the browser capture into test fixtures (real payloads, real envelope nonces)."""

from __future__ import annotations

import json
from pathlib import Path

src = Path(".recon/browser/stealth-demo.json")
data = json.loads(src.read_text(encoding="utf-8"))
out = Path("fixtures")
out.mkdir(exist_ok=True)

for entry in data["exchanges"]:
    if "/api/scan-demo" not in entry["url"] or not entry.get("response"):
        continue
    request_body = json.loads(entry["postData"])
    response_body = json.loads(entry["response"]["body"])
    (out / "stealth_demo_request.json").write_text(json.dumps(request_body, indent=2), encoding="utf-8")
    (out / "stealth_demo_response.json").write_text(json.dumps(response_body, indent=2), encoding="utf-8")
    meta = {
        "captured_from": entry["url"],
        "method": entry["method"],
        "request_headers": {
            k: v
            for k, v in entry["headers"].items()
            if k.lower() in {"content-type", "referer", "user-agent", "origin", "accept"}
        },
        "response_status": entry["response"]["status"],
        "response_headers": {
            k: v
            for k, v in entry["response"]["headers"].items()
            if k.lower() in {"content-type", "server", "cache-control"}
        },
    }
    (out / "stealth_demo_capture_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print("request keys:", sorted(request_body), "| d length:", len(request_body.get("d", "")))
    print("response keys:", sorted(response_body))
    break
