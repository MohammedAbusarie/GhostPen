"""Standalone client for the humanizer's JSON API, reconstructed from a recorded session.

Every request is wrapped in the site's envelope (base64 XOR with a per-request nonce), every
response is unwrapped with the same scheme. Nothing here launches a browser: it replays the exact
calls the web app makes, with your session cookie.

Setup (PowerShell):
    $env:SW_COOKIE = "__Secure-better-auth.session_token=<value>"

Commands:
    python tools/sw_api.py scan     --text "…"
    python tools/sw_api.py humanize --text "…" --level 8 --model ghost-5.2-mini --alts 3
    python tools/sw_api.py pipeline --text "…" --level 8          # humanize → pick → scan

Contract recovered from the capture (docs/API-RECIPES.md):
    POST /api/humanize  {text, level, model, num_alternatives, fp, is_rehumanize, requestId}
        → {sentences:[{id, original, alternatives:[{sentence, rank}]}], requestId,
           requestStatus, parentRequestId, usage{planName,maxWords,humanize{used,limit},scan{…}}}
    POST /api/scan      {text, fp, requestId}
        → {normal_score, sentences:[{id, sentence, score}], requestId, requestStatus, usage{…}}
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from aesp.providers.wire_envelope import EnvelopeCodec  # noqa: E402

BASE = os.environ.get("SW_BASE", "https://stealthwriter.ai")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)
FP_FILE = ROOT / ".recon" / "sw_fp.txt"


def cookie_header() -> str:
    raw = os.environ.get("SW_COOKIE", "").strip()
    if not raw:
        raise SystemExit("set SW_COOKIE='__Secure-better-auth.session_token=<value>'")
    return raw


def fingerprint() -> str:
    """Stable 32-hex device id. Reuses the one your session already reported when known."""
    if FP_FILE.exists():
        value = FP_FILE.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{32}", value):
            return value
    value = uuid.uuid4().hex
    FP_FILE.parent.mkdir(parents=True, exist_ok=True)
    FP_FILE.write_text(value, encoding="utf-8")
    return value


class Client:
    def __init__(self, cookie: str | None = None, fp: str | None = None) -> None:
        self.codec = EnvelopeCodec()
        self.cookie = cookie or cookie_header()
        self.fp = fp or fingerprint()
        self.http = httpx.Client(
            base_url=BASE,
            timeout=180,
            headers={
                "User-Agent": UA,
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": BASE,
                "Referer": f"{BASE}/dashboard/humanizer",
                "Cookie": self.cookie,
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            },
        )

    # -- plumbing ----------------------------------------------------------------
    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        envelope = self.codec.encode({**body, "fp": self.fp, "requestId": str(uuid.uuid4())})
        resp = self.http.post(path, json=envelope)
        if resp.status_code != 200:
            raise SystemExit(f"{path} → {resp.status_code}: {resp.text[:400]}")
        raw = resp.json()
        return self.codec.decode(raw)

    # -- operations --------------------------------------------------------------
    def humanize(
        self,
        text: str,
        *,
        level: int = 8,
        model: str = "ghost-5.2-mini",
        alternatives: int = 3,
        rehumanize: bool = False,
    ) -> dict[str, Any]:
        return self.post(
            "/api/humanize",
            {
                "text": text,
                "level": level,
                "model": model,
                "num_alternatives": alternatives,
                "is_rehumanize": rehumanize,
            },
        )

    def scan(self, text: str) -> dict[str, Any]:
        return self.post("/api/scan", {"text": text})

    # -- helpers -----------------------------------------------------------------
    @staticmethod
    def pick(response: dict[str, Any], choice: int = 0) -> str:
        """Compose the refined text from one alternative per sentence."""
        parts: list[str] = []
        for sentence in response.get("sentences", []):
            alts = sentence.get("alternatives") or []
            text = alts[min(choice, len(alts) - 1)]["sentence"] if alts else sentence.get("original", "")
            if text:
                parts.append(text.strip())
        return " ".join(parts)


def _print_table(title: str, rows: list[tuple[Any, ...]], headers: tuple[str, ...]) -> None:
    print(f"\n=== {title} ===")
    print(" | ".join(headers))
    for row in rows:
        print(" | ".join(str(c) for c in row))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay the humanizer JSON API")
    parser.add_argument("command", choices=["humanize", "scan", "pipeline"])
    parser.add_argument("--text", required=True)
    parser.add_argument("--level", type=int, default=8)
    parser.add_argument("--model", default="ghost-5.2-mini")
    parser.add_argument("--alts", type=int, default=3)
    parser.add_argument("--choice", type=int, default=0, help="which alternative to keep (0 = best)")
    parser.add_argument("--rehumanize", action="store_true")
    parser.add_argument("--json", action="store_true", help="print the raw decoded payload")
    args = parser.parse_args(argv)

    client = Client()
    words = len(args.text.split())
    print(f"words={words} fp={client.fp}")

    if args.command == "scan":
        payload = client.scan(args.text)
        if args.json:
            print(json.dumps(payload, indent=2)[:4000])
        rows = [(s["id"], f"{float(s.get('score', 0)):.4f}", (s.get("sentence") or "")[:70]) for s in payload.get("sentences", [])]
        _print_table(f"scan · normal_score={payload.get('normal_score')}", rows, ("id", "score", "sentence"))
        _print_usage(payload)
        return 0

    if args.command == "humanize":
        payload = client.humanize(
            args.text,
            level=args.level,
            model=args.model,
            alternatives=args.alts,
            rehumanize=args.rehumanize,
        )
        if args.json:
            print(json.dumps(payload, indent=2)[:6000])
        rows = [
            (s["id"], len(s.get("alternatives") or []), ((s.get("alternatives") or [{}])[0].get("sentence") or "")[:70])
            for s in payload.get("sentences", [])
        ]
        _print_table("humanize", rows, ("id", "alts", "chosen"))
        print("\n--- composed text ---")
        print(Client.pick(payload, args.choice))
        _print_usage(payload)
        return 0

    # pipeline: humanize → compose → scan the result
    human = client.humanize(args.text, level=args.level, model=args.model, alternatives=args.alts)
    composed = Client.pick(human, args.choice)
    scan = client.scan(composed)
    scores = [float(s.get("score", 0)) for s in scan.get("sentences", [])]
    flagged = sum(1 for s in scores if s >= 0.6)
    print("\n--- composed text ---")
    print(composed)
    _print_table(
        "verdict",
        [(i, f"{s:.4f}", "FLAGGED" if s >= 0.6 else ("passed" if s <= 0.35 else "uncertain")) for i, s in enumerate(scores)],
        ("id", "score", "status"),
    )
    print(f"\nnormal_score={scan.get('normal_score')} flagged={flagged}/{len(scores)}")
    _print_usage(human)
    print("\nusage after scan:", json.dumps(scan.get("usage"), indent=2))
    return 0


def _print_usage(payload: dict[str, Any]) -> None:
    usage = payload.get("usage") or {}
    if usage:
        print(
            f"\nusage: plan={usage.get('planName')} maxWords={usage.get('maxWords')} "
            f"humanize={usage.get('humanize')} scan={usage.get('scan')}"
        )


if __name__ == "__main__":
    raise SystemExit(main())
