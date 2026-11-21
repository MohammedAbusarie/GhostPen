"""Probe which cookie form authenticates a better-auth session.

Tries the bare session token under every plausible cookie name, plus the exact User-Agent the
session was created with (better-auth binds a session to UA/IP, so a mismatch can invalidate it).
Prints only status codes and whether a user object came back — never the secret value.
"""

from __future__ import annotations

import json
import sys

import httpx

HOST = "https://stealthwriter.ai"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

token = sys.argv[1] if len(sys.argv) > 1 else ""
if not token:
    print("usage: session_probe.py <session-token>")
    raise SystemExit(2)

NAMES = [
    "better-auth.session_token",
    "__Secure-better-auth.session_token",
    "session",
    "__Host-better-auth.session_token",
]


def main() -> int:
    headers_base = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": f"{HOST}/humanizer",
        "Origin": HOST,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        for name in NAMES:
            cookie = f"{name}={token}"
            for method in ("GET", "POST"):
                try:
                    resp = client.request(
                        method,
                        f"{HOST}/api/auth/get-session",
                        headers={**headers_base, "Cookie": cookie},
                    )
                except httpx.HTTPError as exc:
                    print(f"{method:4} {name:38} transport error: {exc}")
                    continue
                body = resp.text[:120].replace("\n", " ")
                verdict = "AUTH" if resp.status_code == 200 and "userId" in resp.text else "no"
                print(f"{method:4} {name:38} {resp.status_code} {verdict:5} {body}")
                if verdict == "AUTH":
                    data = resp.json()
                    print(
                        json.dumps(
                            {
                                "authenticated": True,
                                "cookie_name": name,
                                "email": data.get("user", {}).get("email"),
                                "expires": data.get("session", {}).get("expiresAt"),
                            },
                            indent=2,
                        )
                    )
                    return 0
        print("\nbare token did not authenticate — the signed cookie value is required")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
