"""Which check fires first: disposable-domain block or CAPTCHA?

If the domain check answers before the captcha check, we can test candidate providers without
solving anything and without creating accounts. Probes send a fake password and no token.
"""

from __future__ import annotations

import json

import httpx

HOST = "https://stealthwriter.ai"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

CANDIDATES = [
    "tester@securemail.edu.pl",      # the domain that was refused
    "tester@sharklasers.com",        # guerrilla mail
    "tester@guerrillamailblock.com", # guerrilla mail
    "tester@mail.tm",
    "tester@duck.com",               # DuckDuckGo alias
    "tester@icloud.com",             # iCloud Hide My Email
    "tester@passmail.net",           # Proton Pass alias
    "tester@gmail.com",              # control: definitely allowed
]


def main() -> int:
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": HOST,
        "Referer": f"{HOST}/sign-up",
    }
    print(f"{'address':38} {'status':6} response")
    for address in CANDIDATES:
        body = {"email": address, "password": "Xk9!vQ2mR7pT4wZ8nB3s", "name": "Probe", "callbackURL": "/dashboard/humanizer"}
        try:
            resp = httpx.post(f"{HOST}/api/auth/sign-up/email", headers=headers, json=body, timeout=30)
        except httpx.HTTPError as exc:
            print(f"{address:38} ERR    {exc}")
            continue
        try:
            parsed = resp.json()
            message = parsed.get("message") or parsed.get("error") or json.dumps(parsed)[:120]
            code = parsed.get("code", "")
        except ValueError:
            message, code = resp.text[:120], ""
        print(f"{address:38} {resp.status_code:<6} {code:<18} {str(message)[:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
