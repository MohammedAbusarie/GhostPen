"""Route-existence probe (safe: no accounts, no writes).

Distinguishes "route exists but needs auth/body" (401/403/400/405/415/422) from "no such route"
(404). Used to locate the authenticated humanize/usage endpoints without guessing blindly, and to
map the temp-mail provider's AJAX surface.
"""

from __future__ import annotations

import sys

import httpx

SW = "https://stealthwriter.ai"
TM = "https://etempmail.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SW_CANDIDATES = [
    "/api/humanize",
    "/api/humanize/v2",
    "/api/humanizer",
    "/api/operations/humanize",
    "/api/refine",
    "/api/scan",
    "/api/detect",
    "/api/usage",
    "/api/user/usage",
    "/api/me",
    "/api/auth/session",
    "/api/auth/get-session",
    "/api/auth/sign-up/email",
    "/api/auth/sign-in/email",
    "/api/auth/ok",
]

TM_CANDIDATES = [
    "/api",
    "/api/mail",
    "/api/inbox",
    "/api/v1/mailbox",
    "/ajax",
    "/ajax/mailbox",
    "/mailbox",
    "/api/email",
]


def probe(client: httpx.Client, base: str, paths: list[str]) -> list[tuple[str, int, str]]:
    out = []
    for path in paths:
        try:
            resp = client.post(f"{base}{path}", json={})
            body = resp.text[:90].replace("\n", " ")
            out.append((path, resp.status_code, body))
        except httpx.HTTPError as exc:
            out.append((path, -1, type(exc).__name__))
    return out


def main() -> int:
    headers = {"User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json"}
    with httpx.Client(timeout=25, headers=headers, follow_redirects=False) as client:
        print("=== stealthwriter POST probe ===")
        for path, code, body in probe(client, SW, SW_CANDIDATES):
            verdict = "EXISTS" if code in (400, 401, 403, 405, 415, 422, 429) else "absent"
            print(f"  {code:>4} {verdict:<7} {path}   {body}")
        print("\n=== etempmail POST probe ===")
        for path, code, body in probe(client, TM, TM_CANDIDATES):
            verdict = "EXISTS" if code in (400, 401, 403, 405, 415, 422, 429) else "absent"
            print(f"  {code:>4} {verdict:<7} {path}   {body}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
