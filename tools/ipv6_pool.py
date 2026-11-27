"""Turn one IPv6 /64 into N source addresses, each its own local HTTP proxy.

Why this beats every other free trick
-------------------------------------
A per-IP quota counts *addresses*. A single /64 hands you 2^64 of them, all yours, all routable
without any VPN: bind the outbound socket to `prefix::k` and the far end sees a different client
address for every k. No proxy churn, no node rot, no subscription lists — just your own prefix.

Requirements (both checked before anything starts):
    * an IPv6 route on this machine — native IPv6, or a free 6in4 tunnel such as
      Hurricane Electric's tunnelbroker.net (/48 or /64 routed to your tunnel address);
    * the destination reachable over IPv6 (Cloudflare-fronted hosts are).

This tool starts N minimal HTTP CONNECT proxies on 127.0.0.1, each bound to a distinct source
address, probes them, and merges the working ones into `.recon/proxies.json` — the pool
`src/aesp/net/egress.py` already rotates through.

Usage:

    python tools/ipv6_pool.py --prefix 2001:470:abcd:1234::/64 --count 32
    python tools/ipv6_pool.py --prefix ... --count 16 --verify https://stealthwriter.ai/
    python tools/ipv6_pool.py --prefix ... --count 8 --probe-only

Exit codes: 0 working pool, 2 nothing reachable, 3 no IPv6 route / prefix not bound to this host.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
POOL_FILE = ROOT / ".recon" / "proxies.json"
NODE_DIR = ROOT / ".recon" / "ipv6"
STATE_FILE = NODE_DIR / "prefix.json"


def say(message: str) -> None:
    print(message, flush=True)


def addresses(prefix: str, count: int, *, start: int = 1) -> list[str]:
    """Expand ``2001:db8:1:2::/64`` into ``count`` host addresses."""
    text = prefix.strip()
    if "/" not in text:
        text += "/64"
    net = ipaddress.IPv6Network(text, strict=False)
    if net.prefixlen > 120:
        raise SystemExit(f"{prefix} is too small; a /64 (or wider) is what gives you room")
    base = int(net.network_address)
    out: list[str] = []
    for offset in range(start, start + count):
        out.append(str(ipaddress.IPv6Address(base + offset)))
    return out


# -- minimal CONNECT proxy -------------------------------------------------------


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source_ip: str) -> None:
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
    except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
        writer.close()
        return
    line = header.split(b"\r\n", 1)[0].decode("latin-1", "ignore")
    parts = line.split()
    if len(parts) < 3 or parts[0].upper() != "CONNECT":
        writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    host, _, port_text = parts[1].rpartition(":")
    try:
        port = int(port_text)
    except ValueError:
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    try:
        remote_r, remote_w = await asyncio.open_connection(host.strip("[]"), port, local_addr=(source_ip, 0))
    except OSError as exc:
        say(f"  ! {source_ip} -> {host}:{port} failed: {type(exc).__name__}: {exc}")
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        await writer.drain()
        writer.close()
        return
    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await writer.drain()
    await asyncio.gather(_pump(reader, remote_w), _pump(remote_r, writer))


async def serve(source_ip: str, listen: str, port: int) -> asyncio.AbstractServer:
    return await asyncio.start_server(lambda r, w: _handle(r, w, source_ip), listen, port)


# -- probing --------------------------------------------------------------------


def probe(endpoint: str, timeout: float = 15.0, target: str | None = None) -> dict[str, Any] | None:
    started = time.perf_counter()
    try:
        with httpx.Client(proxy=endpoint, timeout=timeout, trust_env=False, follow_redirects=False) as client:
            resp = client.get("https://api6.ipify.org?format=json")
            if resp.status_code != 200:
                resp = client.get("https://api.ipify.org?format=json")
            if resp.status_code != 200:
                return None
            try:
                exit_ip = str(resp.json().get("ip") or "").strip()
            except ValueError:
                exit_ip = resp.text.strip()
            if not exit_ip:
                return None
            status = 0
            if target:
                site = client.get(target)
                status = site.status_code
                if status >= 400:
                    return None
    except Exception:  # noqa: BLE001 - dead route, refused bind, TLS wall: all "not usable"
        return None
    return {"exit_ip": exit_ip, "latency_ms": round((time.perf_counter() - started) * 1000, 1), "target_status": status}


def write_pool(rows: list[dict[str, Any]], *, base_port: int) -> Path:
    pool: dict[str, Any] = {"version": 1, "endpoints": []}
    if POOL_FILE.exists():
        try:
            pool = json.loads(POOL_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pool = {"version": 1, "endpoints": []}
    kept = [r for r in pool.get("endpoints") or [] if not str(r.get("id", "")).startswith("v6-")]
    pool["endpoints"] = rows + kept
    pool["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pool.setdefault("stats", {})
    pool["stats"]["ipv6_alive"] = len(rows)
    pool["stats"]["ipv6_distinct_exits"] = len({r["exit_ip"] for r in rows})
    pool["stats"]["ipv6_base_port"] = base_port
    POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
    POOL_FILE.write_text(json.dumps(pool, indent=2), encoding="utf-8")
    return POOL_FILE


async def amain(args: argparse.Namespace) -> int:
    pool_addresses = addresses(args.prefix, args.count)
    say(f"prefix {args.prefix} -> {len(pool_addresses)} address(es), first={pool_addresses[0]}")

    # 1. is the prefix actually bound and routable from here?
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("api6.ipify.org", 443, local_addr=(pool_addresses[0], 0)), timeout=10
        )
        writer.close()
        await writer.wait_closed()
        del reader
        say(f"  route check: {pool_addresses[0]} can reach a v6 host")
    except Exception as exc:  # noqa: BLE001
        say(f"  route check FAILED for {pool_addresses[0]}: {type(exc).__name__}: {exc}")
        say("  → this machine has no routed IPv6 prefix. Get one free from tunnelbroker.net (6in4),")
        say("    enable native IPv6 on the line, or use tools/node_pool.py / tools/warp_pool.py instead.")
        return 3

    servers: list[asyncio.AbstractServer] = []
    bindings: list[tuple[int, str]] = []
    for index, address in enumerate(pool_addresses):
        port = args.base_port + index
        try:
            servers.append(await serve(address, args.listen, port))
            bindings.append((port, address))
        except OSError as exc:
            say(f"  ! cannot bind {args.listen}:{port} for {address}: {exc}")
    if not servers:
        say("no listener came up")
        return 3
    say(f"  {len(servers)} proxy listener(s) on {args.listen}:{args.base_port}.., one source address each")

    if args.probe_only:
        for port, address in bindings[: args.probe]:
            info = probe(f"http://{args.listen}:{port}", target=args.verify or None)
            say(f"  {address:<40} -> {info['exit_ip'] if info else 'dead'}")
        for server in servers:
            server.close()
        return 0

    started = time.time()
    rows: list[dict[str, Any]] = []
    for port, address in bindings:
        info = probe(f"http://{args.listen}:{port}", timeout=args.timeout, target=args.verify or None)
        if info is None:
            continue
        rows.append(
            {
                "id": f"v6-{port - args.base_port:03d}",
                "scheme": "http",
                "host": args.listen,
                "port": port,
                "label": "ipv6-/64",
                "source": "ipv6_pool",
                "exit_ip": info["exit_ip"],
                "latency_ms": info["latency_ms"],
            }
        )
    say(f"  probe: {len(rows)}/{len(bindings)} alive in {time.time() - started:.0f}s")
    for row in rows[:10]:
        say(f"    {row['exit_ip']:<40} {row['latency_ms']:>7.0f} ms  {row['id']}")

    if not rows:
        say("nothing answered; the prefix may be routed but blocked upstream")
        for server in servers:
            server.close()
        return 2

    path = write_pool(rows, base_port=args.base_port)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps({"prefix": args.prefix, "base_port": args.base_port, "count": len(bindings)}, indent=2),
        encoding="utf-8",
    )
    say(f"merged {len(rows)} endpoint(s) -> {path.relative_to(ROOT)}")
    say("proxies stay up while this process runs; Ctrl-C to stop them")
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        for server in servers:
            server.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IPv6 /64 source-address proxy pool")
    parser.add_argument("--prefix", required=True, help="e.g. 2001:470:abcd:1234::/64")
    parser.add_argument("--count", type=int, default=32, help="addresses to use (default 32)")
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--base-port", type=int, default=27000)
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--probe", type=int, default=8, help="addresses to print with --probe-only")
    parser.add_argument("--probe-only", action="store_true")
    parser.add_argument("--verify", default="", help="also require this URL to answer (vendor site)")
    args = parser.parse_args(argv)
    NODE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
