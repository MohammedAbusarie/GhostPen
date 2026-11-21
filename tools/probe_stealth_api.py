"""Live probe: POST the public demo scan endpoint with the recovered envelope.

Read-only reconnaissance of a public, unauthenticated endpoint. Prints the decoded response shape
so the adapter's JSON paths can be written against reality instead of guesses.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from aesp.providers.wire_envelope import EnvelopeCodec  # noqa: E402

BASE = "https://stealthwriter.ai"
TEXT = (
    "Regular exercise improves cognitive function and memory retention. "
    "It also lowers the risk of neurodegenerative disease."
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": BASE,
    "Referer": f"{BASE}/ai-detector",
}


def main() -> int:
    codec = EnvelopeCodec()
    body = codec.encode({"text": TEXT, "fp": str(uuid.uuid4()), "version": "2", "requestId": str(uuid.uuid4())})
    with httpx.Client(timeout=45, headers=HEADERS, follow_redirects=True) as client:
        resp = client.post(f"{BASE}/api/scan-demo", json=body)
        print("status:", resp.status_code)
        print("server:", resp.headers.get("server"), "| cf-ray:", resp.headers.get("cf-ray"))
        print("content-type:", resp.headers.get("content-type"))
        raw = resp.json()
        contract = codec.detect(raw)
        print("contract:", json.dumps(contract))
        if contract["schema"] == "envelope" and contract["ok"]:
            decoded = codec.decode(raw)
            print("decoded keys:", sorted(decoded.keys()))
            print(json.dumps(decoded, indent=2)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
