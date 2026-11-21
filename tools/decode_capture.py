"""Decode the captured /api/humanize exchange and report the contract."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from aesp.providers.wire_envelope import EnvelopeCodec  # noqa: E402

path = Path(sys.argv[1] if len(sys.argv) > 1 else ".recon/browser/live/humanize-capture.json")
data = json.loads(path.read_text(encoding="utf-8"))
codec = EnvelopeCodec()

calls = [c for c in data.get("api", []) if "/api/humanize" in c["url"]]
print(f"humanize calls: {len(calls)}")
for call in calls:
    print("\n=== call ===")
    print("status:", call["status"], "| method:", call["method"], "| url:", call["url"])
    raw_req = call.get("requestBody") or ""
    raw_res = call.get("responseBody") or ""
    print("request bytes:", len(raw_req), "| response bytes:", len(raw_res))
    try:
        req_env = json.loads(raw_req)
    except ValueError:
        req_env = None
    if isinstance(req_env, dict) and "d" in req_env:
        decoded_req = codec.decode(req_env)
        print("-- decoded request --")
        print(json.dumps(decoded_req, indent=2, ensure_ascii=False)[:1200])
    try:
        res_env = json.loads(raw_res)
    except ValueError:
        res_env = None
    if isinstance(res_env, dict) and "d" in res_env:
        decoded_res = codec.decode(res_env)
        print("-- decoded response keys --", sorted(decoded_res.keys()) if isinstance(decoded_res, dict) else type(decoded_res))
        print(json.dumps(decoded_res, indent=2, ensure_ascii=False)[:2500])
    else:
        print("response was truncated or not an envelope; first 200 chars:", raw_res[:200])
