"""Iteratively pull every chunk the app references, then grep for API routes.

Evidence-first: we follow the real import graph the shipped bundles declare, instead of guessing
paths. Each round prints what it discovered; stop when no new chunk appears (fixed point).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import httpx

BASE = "https://stealthwriter.ai"
ROOT = Path(__file__).resolve().parents[1] / ".recon" / "chunks"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CHUNK_REF = re.compile(r"static/immutable/(?:chunks|media)/[A-Za-z0-9\-_\.]+\.(?:js|css)")
BARE_REF = re.compile(r"[\"']([0-9a-z][0-9a-z\-_]{6,40})\.js[\"']")


def main() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": UA, "Accept": "*/*", "Referer": f"{BASE}/humanizer"}
    with httpx.Client(timeout=40, headers=headers, follow_redirects=True) as client:
        for round_no in range(1, 5):
            local = {p.name for p in ROOT.glob("*.js")}
            wanted: set[str] = set()
            for path in ROOT.glob("*.js"):
                text = path.read_text(encoding="utf-8", errors="ignore")
                for m in CHUNK_REF.finditer(text):
                    wanted.add(m.group(0).split("/")[-1])
                for m in BARE_REF.finditer(text):
                    wanted.add(f"{m.group(1)}.js")
            new = sorted(wanted - local)
            print(f"round {round_no}: local={len(local)} referenced={len(wanted)} new={len(new)}")
            if not new:
                break
            for name in new:
                for prefix in ("static/immutable/chunks/", "static/chunks/"):
                    url = f"{BASE}/_next/{prefix}{name}"
                    try:
                        resp = client.get(url)
                    except httpx.HTTPError:
                        continue
                    if resp.status_code == 200 and resp.content:
                        (ROOT / name).write_bytes(resp.content)
                        break

    files = sorted(ROOT.glob("*.js"))
    total = sum(p.stat().st_size for p in files)
    print(f"\nchunks: {len(files)} files, {total / 1_048_576:.2f} MB")

    api_hits: dict[str, set[str]] = {}
    patterns = {
        "api": re.compile(r"/api/[A-Za-z0-9\-_/]+"),
        "fetch": re.compile(r"fetch\(\s*[\"'`]([^\"'`]+)"),
    }
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore")
        for kind, rx in patterns.items():
            for m in rx.finditer(text):
                value = m.group(1) if kind == "fetch" else m.group(0)
                if value.startswith(("http", "/")):
                    api_hits.setdefault(value, set()).add(path.name)
    print("\n=== discovered routes ===")
    for value in sorted(api_hits):
        print(f"  {value}   [{', '.join(sorted(api_hits[value])[:2])}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
