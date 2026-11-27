"""One-command egress bootstrap: make *this* machine able to rotate exit IPs.

What it does (idempotent — safe to re-run, also the daily refresh):

    1. preflight   python version, httpx, socks5 support, reachability of the vendor host
    2. install     sing-box for this OS/arch into .recon/bin
    3. fetch       public VLESS/Trojan/VMess subscription lists -> .recon/nodes/nodes.json
    4. start       one local SOCKS5 inbound per node (sing-box, ports --base-port+)
    5. sync        drop nodes that cannot reach the vendor, merge survivors into
                   .recon/proxies.json (the file src/aesp/net/egress.py rotates through)
    6. report      pool size, distinct exit IPs, and the resulting daily request budget

What is *machine-local* (never in git, never shared): `.recon/` (binaries, nodes, pool file, pid
files) and `data/` (account bank, vault). What is identical everywhere: the code, the config,
the tests. What differs per network: whether UDP is open (WARP), whether IPv6 exists, and how many
subscription nodes are alive — the numbers, not the procedure.

Usage:

    python tools/bootstrap_egress.py                  # full run, 100 nodes
    python tools/bootstrap_egress.py --nodes 150      # wider sweep when yield is thin
    python tools/bootstrap_egress.py --skip-fetch     # reuse .recon/nodes/nodes.json
    python tools/bootstrap_egress.py --refresh        # start + sync only (daily refresh)

Exit codes: 0 pool is usable, 2 pool came up empty, 3 environment/preflight problem.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402
import proxy_pool  # noqa: E402  (only for the pool summary)


def say(message: str) -> None:
    print(message, flush=True)


def preflight(target: str) -> list[str]:
    """Return a list of blocking problems; empty means go."""
    problems: list[str] = []
    if sys.version_info < (3, 11):
        problems.append(f"python {sys.version.split()[0]} is too old; need 3.11+")
    try:
        import socksio  # noqa: F401
    except ImportError:
        problems.append('socks5 unsupported: pip install "httpx[socks]"  (needed for socks5:// nodes)')
    try:
        with httpx.Client(timeout=20, follow_redirects=True, trust_env=False) as client:
            direct = client.get("https://api.ipify.org?format=json").json().get("ip")
        with httpx.Client(timeout=20, follow_redirects=True, trust_env=False) as client:
            status = client.get(target).status_code
        say(f"  direct egress      {direct}")
        say(f"  vendor reachable   HTTP {status} for {target}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"no working direct internet: {type(exc).__name__}: {exc}")
    # IPv6 is informational: absent means "do not bother with /64 rotation here".
    try:
        with httpx.Client(timeout=10, trust_env=False) as client:
            v6 = client.get("https://api6.ipify.org").text.strip()
        say(f"  ipv6 egress        {v6}")
    except Exception:  # noqa: BLE001
        say("  ipv6 egress        none (no /64 rotation on this line)")
    return problems


def run(command: str, **flags: Any) -> int:
    import node_pool

    argv = [command]
    for key, value in flags.items():
        if value is None or value is False:
            continue
        option = f"--{key.replace('_', '-')}"
        if value is True:
            argv.append(option)
        else:
            argv.extend([option, str(value)])
    return node_pool.main(argv)


def pool_summary() -> dict[str, Any]:
    path = ROOT / ".recon" / "proxies.json"
    if not path.exists():
        return {"endpoints": 0, "distinct_exit_ips": 0}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {"endpoints": 0, "distinct_exit_ips": 0}
    rows = doc.get("endpoints") or []
    return {
        "endpoints": len(rows),
        "distinct_exit_ips": len({r.get("exit_ip") for r in rows if r.get("exit_ip")}),
        "updated_at": doc.get("updated_at"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap egress rotation on this machine")
    parser.add_argument("--nodes", type=int, default=100, help="inbounds to start (default 100)")
    parser.add_argument("--fetch-limit", type=int, default=400, help="URIs to keep when fetching")
    parser.add_argument("--base-port", type=int, default=26000)
    parser.add_argument("--workers", type=int, default=24)
    parser.add_argument("--target", default="https://stealthwriter.ai/")
    parser.add_argument("--skip-fetch", action="store_true")
    parser.add_argument("--refresh", action="store_true", help="start + sync only")
    args = parser.parse_args(argv)

    say(f"bootstrap egress · {sys.platform}/{os.name} · python {sys.version.split()[0]}")
    problems = preflight(args.target)
    if problems:
        for problem in problems:
            say(f"  BLOCKED {problem}")
        return 3

    if not args.refresh:
        if run("install") != 0:
            say("install failed")
            return 3
        if not args.skip_fetch:
            if run("fetch", limit=args.fetch_limit) != 0:
                say("no nodes fetched; check the `nodes:` list in config/egress.yaml")
                return 2
    started = time.time()
    if run("start", count=args.nodes, base_port=args.base_port, workers=args.workers) != 0:
        say("sing-box did not come up")
        return 3
    if run("sync", target=args.target, workers=args.workers) != 0:
        say("no node reached the vendor; retry later or widen --nodes")
        return 2

    summary = pool_summary()
    exits = int(summary["distinct_exit_ips"])
    say("")
    say(f"pool: {summary['endpoints']} endpoint(s), {exits} distinct exit IP(s), updated {summary.get('updated_at')}")
    say(f"daily budget: ({exits} + 1) x 20 = {(exits + 1) * 20} humanize requests (~{(exits + 1) * 20 * 1000:,} words)")
    if exits == 0:
        say("empty pool: rerun with --nodes 200, or use a v6/WARP-capable line")
        return 2
    say(f"done in {time.time() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
