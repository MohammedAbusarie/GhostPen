"""Check one or more candidate Cookie header values against the session endpoint.

Prints status + the authenticated email. Never prints the cookie itself.
Usage: session_check.py "name=value" ["name=value2" ...]
"""

from __future__ import annotations

import sys

import httpx

HOST = "https://stealthwriter.ai"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)


def main(candidates: list[str]) -> int:
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": f"{HOST}/humanizer",
        "Origin": HOST,
    }
    best = None
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        for cookie in candidates:
            try:
                resp = client.get(f"{HOST}/api/auth/get-session", headers={**headers, "Cookie": cookie})
            except httpx.HTTPError as exc:
                print(f"transport error for candidate: {exc}")
                continue
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else None
            email = None
            if isinstance(body, dict):
                email = (body.get("user") or {}).get("email")
            label = cookie.split("=", 1)[0]
            print(f"{resp.status_code} {label:38} email={email}")
            if email:
                best = cookie
    if best:
        print("\nAUTHENTICATED")
        return 0
    print("\nnone of the candidates authenticated")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
