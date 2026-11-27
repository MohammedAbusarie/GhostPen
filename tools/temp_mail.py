"""Throwaway inbox that needs no credentials and no browser — a code sink for sign-ups.

Guerrilla Mail answers plain GET/JSON, so it can be driven from code (its own ``f=`` verbs, as
documented in ``config/mailbox/guerrillamail.yaml``). This module keeps the session token per
address on disk so a later call can read the same mailbox.

Commands
--------
    python tools/temp_mail.py new [--user NAME]
        Allocate an address; print it on stdout; state in .recon/temp_mail/<address>.json

    python tools/temp_mail.py list --email ADDRESS
        Print the mailbox contents (subject / sender / age) for debugging.

    python tools/temp_mail.py code --email ADDRESS [--after EPOCH] [--exclude 111,222] [--wait 120]
        Print the newest verification code that arrived after EPOCH (unix seconds) and is not in
        --exclude. Exit 0 found · 3 nothing in the window · 4 unknown mailbox.

Read-only in spirit: messages are fetched, never deleted, and nothing is sent from the address.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = ROOT / ".recon" / "temp_mail"
BASE = "https://api.guerrillamail.com/ajax.php"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"


def call(params: dict[str, str]) -> dict:
    url = f"{BASE}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def state_path(address: str) -> Path:
    return STATE_DIR / f"{address.replace('/', '_')}.json"


def load_state(address: str) -> dict:
    path = state_path(address)
    if not path.exists():
        raise SystemExit(f"unknown mailbox: {address} (state file missing)")
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(address: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_path(address).write_text(json.dumps(data, indent=2), encoding="utf-8")


def extract_code(text: str) -> str | None:
    if not text:
        return None
    match = re.search(r"(?i)(?:code|verification|otp)[^0-9]{0,40}([0-9]{4,8})", text)
    if match:
        return match.group(1)
    match = re.search(r"\b([0-9]{6})\b", text)
    if match:
        return match.group(1)
    match = re.search(r"\b([0-9]{4,8})\b", text)
    return match.group(1) if match else None


def cmd_new(args: argparse.Namespace) -> int:
    data = call({"f": "get_email_address", "lang": "en", "site": "guerrillamail.com"})
    address = data.get("email_addr")
    token = data.get("sid_token")
    if not address or not token:
        print("allocation failed", file=sys.stderr)
        return 5
    if args.user:
        named = call({"f": "set_email_user", "email_user": args.user, "sid_token": token})
        if named.get("email_addr"):
            address = named["email_addr"]
    save_state(address, {"email": address, "sid_token": token, "created": int(time.time())})
    print(address)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    state = load_state(args.email)
    data = call({"f": "get_email_list", "offset": "0", "sid_token": state["sid_token"]})
    for item in data.get("list", [])[:20]:
        print(f"{item.get('mail_id')} | {item.get('mail_from')} | {item.get('mail_subject')} | {item.get('mail_timestamp')}")
    return 0


def cmd_code(args: argparse.Namespace) -> int:
    state = load_state(args.email)
    excluded = {part.strip() for part in (args.exclude or "").split(",") if part.strip()}
    deadline = time.time() + max(0, args.wait)
    seen: set[str] = set()
    while True:
        try:
            listing = call({"f": "get_email_list", "offset": "0", "sid_token": state["sid_token"]})
        except OSError as exc:
            print(f"mailbox error: {exc}", file=sys.stderr)
            listing = {"list": []}
        for item in listing.get("list", []):
            mail_id = str(item.get("mail_id"))
            if mail_id in seen:
                continue
            seen.add(mail_id)
            ts = int(item.get("mail_timestamp") or 0)
            if args.after and ts and ts < args.after - 5:
                continue
            subject = item.get("mail_subject") or ""
            if args.from_hint and args.from_hint.lower() not in f"{item.get('mail_from', '')} {subject}".lower():
                continue
            try:
                full = call({"f": "fetch_email", "email_id": mail_id, "sid_token": state["sid_token"]})
            except OSError:
                continue
            body = f"{subject}\n{full.get('mail_body', '')}"
            code = extract_code(body)
            if code and code not in excluded:
                print(code)
                return 0
        if time.time() >= deadline:
            print("no code in window", file=sys.stderr)
            return 3
        time.sleep(4)


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    new = sub.add_parser("new")
    new.add_argument("--user", default=None)
    new.set_defaults(func=cmd_new)

    lst = sub.add_parser("list")
    lst.add_argument("--email", required=True)
    lst.set_defaults(func=cmd_list)

    code = sub.add_parser("code")
    code.add_argument("--email", required=True)
    code.add_argument("--after", type=int, default=0)
    code.add_argument("--exclude", default="")
    code.add_argument("--from-hint", default="stealthwriter")
    code.add_argument("--wait", type=int, default=120)
    code.set_defaults(func=cmd_code)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
