"""Import recorded sessions into the AESP account bank (accounts + vault + live quotas).

Reads .recon/accounts/*.json produced by tools/account_bank_recorder.mjs, verifies each session,
re-reads its quota from GET /api/usage (no quota spend), and writes:

  accounts          one row per identity (label = email, plan, limits)
  credentials       encrypted {cookies, email, user_id} via SecretVault
  account_state     words_remaining / tries_remaining / status

Usage:
    python tools/import_bank.py [--provider humanizerWeb.default]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aesp.core.db import Database  # noqa: E402
from aesp.core.ids import new_id  # noqa: E402
from aesp.providers.accounts import AccountBank, AccountStatus  # noqa: E402
from aesp.providers.wire_envelope import EnvelopeCodec  # noqa: E402
from aesp.secrets.vault import SecretVault  # noqa: E402

HOST = "https://stealthwriter.ai"
BANK_ROOTS = [ROOT / ".recon" / "accounts", ROOT / ".recon" / "browser-runner" / ".recon" / "accounts"]
DB_PATH = ROOT / "data" / "aesp.db"


def verify(record: dict) -> tuple[dict | None, dict | None]:
    """Return (session, usage) as the live server sees them, or (None, None) if the cookie died."""
    headers = {
        "User-Agent": record.get("user_agent") or "Mozilla/5.0",
        "Accept": "application/json",
        "Referer": f"{HOST}/dashboard/humanizer",
        "Origin": HOST,
        "Cookie": f"{record['cookie_name']}={record['cookie_value']}",
    }
    try:
        session = httpx.get(f"{HOST}/api/auth/get-session", headers=headers, timeout=30).json()
    except httpx.HTTPError:
        return None, None
    if not (session or {}).get("user"):
        return None, None
    usage = None
    try:
        raw = httpx.get(f"{HOST}/api/usage", headers=headers, timeout=30).json()
        usage = EnvelopeCodec().decode(raw)
    except (httpx.HTTPError, ValueError):
        usage = None
    return session, usage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="humanizerWeb.default")
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args(argv)

    files = [p for root in BANK_ROOTS if root.exists() for p in root.glob("*.json") if p.name != "bank-summary.json"]
    if not files:
        print("no recorded accounts — run tools/brave_bank_recorder.mjs first")
        return 2

    db = Database.open(args.db)
    db.executemany(
        "INSERT OR IGNORE INTO providers(id, kind, version, enabled, priority, config, capabilities,"
        " created_at, updated_at, notes) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (
                args.provider,
                "stealth_web",
                "0.1.0",
                1,
                20,
                json.dumps({"base_url": HOST, "endpoints": {"humanize": "/api/humanize", "scan": "/api/scan", "usage": "/api/usage"}}),
                json.dumps({"max_words_per_request": 1000, "max_items_per_request": 1}),
                _now(),
                _now(),
                "imported by tools/import_bank.py",
            )
        ],
    )
    vault = SecretVault(db, key_provider=os.environ.get("AESP_MASTER_KEY") or "aesp-local-dev-key")
    bank = AccountBank(db)

    imported = 0
    for path in sorted(files):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not (record.get("cookie_name") and record.get("cookie_value")):
            print(f"  SKIP {path.name}: no session cookie recorded")
            continue
        session, usage = verify(record)
        if not session:
            print(f"  SKIP {record['email']}: session no longer valid")
            continue
        email = session["user"]["email"]
        # One row per identity: re-imports refresh the credential and the quota instead of
        # piling up duplicate accounts for the same address.
        existing = db.query(
            "SELECT id FROM accounts WHERE label = ? AND provider_id = ?",
            (email, args.provider),
        )
        account_id = existing[0]["id"] if existing else new_id("account")
        credential_id = vault.put(
            args.provider,
            email,
            {
                "cookies": {record["cookie_name"]: record["cookie_value"]},
                "email": email,
                "user_id": session["user"].get("id"),
            },
        )
        limits = {
            "plan": (usage or {}).get("planName"),
            "max_words": (usage or {}).get("maxWords"),
            "humanize_limit": ((usage or {}).get("humanize") or {}).get("limit"),
            "scan_limit": ((usage or {}).get("scan") or {}).get("limit"),
        }
        if existing:
            db.execute(
                "UPDATE accounts SET credential_id = ?, plan = ?, limits = ? WHERE id = ?",
                (credential_id, str(limits["plan"] or "unknown"), json.dumps(limits), account_id),
            )
        else:
            db.execute(
                "INSERT INTO accounts(id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    account_id,
                    args.provider,
                    email,
                    credential_id,
                    str(limits["plan"] or "unknown"),
                    1,
                    json.dumps(limits),
                    _now(),
                    f"imported from {path.name}",
                ),
            )
        humanize_left = ((usage or {}).get("humanize") or {}).get("limit", 0) - ((usage or {}).get("humanize") or {}).get("used", 0)
        scan_left = ((usage or {}).get("scan") or {}).get("limit", 0) - ((usage or {}).get("scan") or {}).get("used", 0)
        db.execute(
            "INSERT OR REPLACE INTO account_state(account_id, provider_id, status, email, words_remaining,"
            " tries_remaining, provisioned_at, notes) VALUES (?,?,?,?,?,?,?,?)",
            (
                account_id,
                args.provider,
                AccountStatus.ACTIVE.value,
                email,
                int(humanize_left) * int(limits["max_words"] or 1000),
                int(humanize_left),
                _now(),
                f"scan_left={scan_left}",
            ),
        )
        imported += 1
        print(
            f"  OK   {email}: plan={limits['plan']} humanize_left={humanize_left} scan_left={scan_left} "
            f"-> account {account_id}"
        )

    print(f"\nimported {imported} account(s) into {args.db}")
    print("bank summary:", json.dumps(bank.summary(args.provider), indent=2))
    return 0


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


if __name__ == "__main__":
    raise SystemExit(main())
