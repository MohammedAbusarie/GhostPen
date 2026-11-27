"""Today's capacity plan: accounts × trials, exit IPs × per-IP cap, and what a job can actually do.

The pipeline has two independent walls — per account and per source address. This prints both,
plus the arithmetic an agent should do before dispatching: how many requests the bank allows, how
many the pool allows, and which one binds.

Usage:

    python tools/capacity_plan.py                  # human-readable
    python tools/capacity_plan.py --json           # machine-readable
    python tools/capacity_plan.py --accounts 10    # what would N accounts need?

Exit codes: 0 plan printed (capacity may be short), 3 the bank cannot be read.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

DB_PATH = ROOT / "data" / "aesp.db"
POOL_PATH = ROOT / ".recon" / "proxies.json"
PROVIDERS_DIR = ROOT / "config" / "providers"


def load_accounts() -> list[dict[str, Any]]:
    if not DB_PATH.exists():
        raise SystemExit(f"no bank at {DB_PATH} (run tools/import_bank.py first)")
    from aesp.core.db import Database

    db = Database.open(DB_PATH)
    rows = db.query(
        "SELECT a.id, a.label, a.plan, a.enabled, "
        "       s.tries_remaining, s.words_remaining, s.status, s.email "
        "FROM accounts a LEFT JOIN account_state s ON s.account_id = a.id"
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        keys = row.keys() if hasattr(row, "keys") else None
        get = (lambda k: row[k]) if keys else (lambda k: row[list(keys or ())[0]])
        out.append(
            {
                "id": get("id"),
                "label": get("label") or get("email") or get("id"),
                "plan": get("plan"),
                "enabled": bool(get("enabled")),
                "tries_remaining": get("tries_remaining"),
                "words_remaining": get("words_remaining"),
                "status": get("status") or "unknown",
            }
        )
    return out


def load_pool() -> dict[str, Any]:
    if not POOL_PATH.exists():
        return {"endpoints": 0, "exits": [], "updated_at": None}
    try:
        doc = json.loads(POOL_PATH.read_text(encoding="utf-8"))
    except ValueError:
        return {"endpoints": 0, "exits": [], "updated_at": None}
    rows = doc.get("endpoints") or []
    return {
        "endpoints": len(rows),
        "exits": sorted({r["exit_ip"] for r in rows if r.get("exit_ip")}),
        "updated_at": doc.get("updated_at"),
    }


def per_request_words() -> int:
    """Read the word cap from whichever provider row declares a session contract."""
    try:
        import yaml
    except ImportError:  # pragma: no cover
        return 1000
    best = 1000
    for path in sorted(PROVIDERS_DIR.glob("*.yaml")):
        try:
            rows = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        except Exception:  # noqa: BLE001
            continue
        for row in rows if isinstance(rows, list) else [rows]:
            caps = (row or {}).get("capabilities") or {}
            value = caps.get("max_words_per_request")
            if isinstance(value, int) and value > 0:
                best = value
    return best


def build_plan(ip_cap: int, accounts_override: int | None) -> dict[str, Any]:
    accounts = [a for a in load_accounts() if a["enabled"]]
    pool = load_pool()
    exits = len(pool["exits"])
    words = per_request_words()

    total_trials = sum(int(a["tries_remaining"] or 0) for a in accounts)
    ip_capacity = (exits + 1) * ip_cap  # pool exits + the machine's own line
    if accounts_override is not None:
        ip_capacity_needed = accounts_override * 10
    else:
        ip_capacity_needed = total_trials

    binding = "accounts" if total_trials <= ip_capacity else "ip"
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "accounts": accounts,
        "accounts_enabled": len(accounts),
        "trials_left": total_trials,
        "pool": {
            "endpoints": pool["endpoints"],
            "distinct_exits": exits,
            "updated_at": pool["updated_at"],
            "exits": pool["exits"],
        },
        "ip_cap_per_day": ip_cap,
        "ip_capacity_per_day": ip_capacity,
        "requests_needed": ip_capacity_needed,
        "binding_constraint": binding,
        "words_per_request": words,
        "words_available_today": min(total_trials, ip_capacity) * words,
        "deficit": max(0, ip_capacity_needed - ip_capacity),
        "exits_needed": max(0, -(-ip_capacity_needed // ip_cap) - 1),
    }


def print_plan(plan: dict[str, Any]) -> None:
    print(f"generated {plan['generated_at']}")
    print(f"accounts enabled : {plan['accounts_enabled']}")
    for row in sorted(plan["accounts"], key=lambda r: int(r["tries_remaining"] or 0), reverse=True):
        left = row["tries_remaining"]
        print(f"  {str(row['label'])[:34]:<34} {row['plan'] or '?':<6} trials_left={left if left is not None else '?'}")
    print(f"trials left (sum): {plan['trials_left']}")
    print(
        f"pool             : {plan['pool']['endpoints']} endpoint(s), "
        f"{plan['pool']['distinct_exits']} distinct exit IP(s), updated {plan['pool']['updated_at']}"
    )
    for ip in plan["pool"]["exits"]:
        print(f"  exit {ip}")
    print(f"ip cap           : {plan['ip_cap_per_day']} requests/day per address")
    print(f"ip capacity      : ({plan['pool']['distinct_exits']} + 1) x {plan['ip_cap_per_day']} = {plan['ip_capacity_per_day']}")
    print(f"requests needed  : {plan['requests_needed']}")
    print(f"binding wall     : {plan['binding_constraint']}")
    print(f"words available  : {plan['words_available_today']:,} ({plan['words_per_request']} per request)")
    if plan["deficit"]:
        print(
            f"SHORT BY         : {plan['deficit']} requests — need {plan['exits_needed']} more distinct "
            f"exit(s); run: python tools\\bootstrap_egress.py --nodes 200"
        )
    else:
        print("verdict         : enough for a full bank sweep today")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Today's humanize capacity across bank and pool")
    parser.add_argument("--ip-cap", type=int, default=20, help="free-tier requests/day per source IP")
    parser.add_argument("--accounts", type=int, default=None, help="plan for N accounts instead of live trials")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    plan = build_plan(args.ip_cap, args.accounts)
    if args.json:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
    else:
        print_plan(plan)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())
