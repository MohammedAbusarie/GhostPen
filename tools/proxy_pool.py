"""Harvest, validate and maintain the egress proxy pool used by ``aesp.net.egress``.

Two-step model, because public proxy lists are 95% dead and 99% useless behind Cloudflare:

    fetch  → pull every configured source into ``.recon/proxies.raw.txt`` (cheap, no validation)
    check  → probe candidates concurrently and write ``.recon/proxies.json`` (the pool file)

Validation per candidate:
    1. exit-IP oracle (``validation.ip_url``) — must answer with an IP in time
    2. vendor-target gate (``validation.target_url``) — a proxy that cannot reach the host the
       pipeline actually calls is worthless, even if it pings
    3. deduplicate by exit IP — two endpoints that egress from the same address share the same
       per-IP cap, so only the faster one is kept

Commands (run from the repo root):

    python tools/proxy_pool.py fetch
    python tools/proxy_pool.py check --limit 400 --keep 30
    python tools/proxy_pool.py stats
    python tools/proxy_pool.py probe http://1.2.3.4:8080
    python tools/proxy_pool.py rotate-demo --count 3
    python tools/proxy_pool.py prune --max-age-hours 12
    python tools/proxy_pool.py export --format env

Exit codes: 0 ok, 2 nothing usable found, 3 configuration problem.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

RAW_FILE = ROOT / ".recon" / "proxies.raw.txt"
POOL_FILE = ROOT / ".recon" / "proxies.json"
CONFIG_FILE = ROOT / "config" / "egress.yaml"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)


# -- config ---------------------------------------------------------------------


def load_config(path: Path = CONFIG_FILE) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"missing {path}")
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise SystemExit(f"{path} must be a mapping")
    return doc


def validation_cfg(doc: dict[str, Any]) -> dict[str, Any]:
    cfg = {
        "ip_url": "https://api.ipify.org?format=json",
        "target_url": "https://stealthwriter.ai/",
        "concurrency": 40,
        "timeout_s": 12,
        "max_latency_ms": 6000,
        "keep": 40,
    }
    cfg.update(doc.get("validation") or {})
    return cfg


# -- parsing --------------------------------------------------------------------


def normalize(spec: str, scheme: str = "http") -> str | None:
    """``1.2.3.4:8080`` / ``http://host:port`` → ``scheme://host:port`` (credentials preserved)."""
    text = str(spec).strip()
    if not text or text.startswith("#"):
        return None
    if "://" in text:
        parts = urlsplit(text)
        if not parts.hostname or not parts.port:
            return None
        auth = ""
        if parts.username:
            auth = f"{parts.username}:{parts.password or ''}@"
        return f"{parts.scheme}://{auth}{parts.hostname}:{parts.port}"
    host, _, port = text.partition(":")
    if not host or not port.isdigit():
        return None
    return f"{scheme}://{host}:{port}"


def parse_source(text: str, source: dict[str, Any]) -> list[str]:
    """Turn one source payload into normalized proxy specs."""
    scheme = str(source.get("scheme", "http"))
    parser = source.get("parse")
    out: list[str] = []
    if parser == "geonode":
        try:
            rows = json.loads(text).get("data") or []
        except ValueError:
            return []
        for row in rows:
            if not isinstance(row, dict):
                continue
            proto = str((row.get("protocols") or scheme)[0]).lower()
            spec = normalize(f"{row.get('ip')}:{row.get('port')}", "socks5" if "socks" in proto else "http")
            if spec:
                out.append(spec)
        return out
    for line in text.splitlines():
        spec = normalize(line, scheme)
        if spec:
            out.append(spec)
    return out


# -- fetch ----------------------------------------------------------------------


async def fetch_sources(doc: dict[str, Any]) -> list[tuple[str, str]]:
    sources = doc.get("sources") or []
    found: list[tuple[str, str]] = []
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers={"User-Agent": UA}) as client:
        for source in sources:
            url = source.get("url")
            if not url:
                continue
            try:
                resp = await client.get(str(url))
            except httpx.HTTPError as exc:
                print(f"  ! {source.get('id')}: {type(exc).__name__}", file=sys.stderr)
                continue
            if resp.status_code >= 400:
                print(f"  ! {source.get('id')}: HTTP {resp.status_code}", file=sys.stderr)
                continue
            specs = parse_source(resp.text, source)
            for spec in specs:
                found.append((spec, str(source.get("id", "source"))))
            print(f"  + {source.get('id')}: {len(specs)} candidate(s)")
    return found


def cmd_fetch(args: argparse.Namespace) -> int:
    doc = load_config()
    rows = asyncio.run(fetch_sources(doc))
    if not rows:
        print("no candidates; check config/egress.yaml sources", file=sys.stderr)
        return 2
    seen: dict[str, str] = {}
    for spec, source in rows:
        seen.setdefault(spec, source)
    RAW_FILE.parent.mkdir(parents=True, exist_ok=True)
    RAW_FILE.write_text(
        "\n".join(f"{spec}|{source}" for spec, source in seen.items()) + "\n", encoding="utf-8"
    )
    print(f"wrote {len(seen)} unique candidate(s) -> {RAW_FILE.relative_to(ROOT)}")
    return 0


def read_raw() -> list[str]:
    if not RAW_FILE.exists():
        return []
    out: list[str] = []
    for line in RAW_FILE.read_text(encoding="utf-8").splitlines():
        spec = line.split("|", 1)[0].strip()
        if spec:
            out.append(spec)
    return out


# -- check ----------------------------------------------------------------------


def endpoint_id(spec: str) -> str:
    parts = urlsplit(spec)
    scheme = "socks5" if parts.scheme.startswith("socks") else "http"
    host = (parts.hostname or "0").replace(".", "-")
    return f"{scheme}-{host}-{parts.port}"


async def probe_one(
    client_factory: Any,
    spec: str,
    cfg: dict[str, Any],
    sem: asyncio.Semaphore,
) -> dict[str, Any] | None:
    async with sem:
        started = time.perf_counter()
        try:
            async with client_factory(spec) as client:
                ip_resp = await client.get(str(cfg["ip_url"]))
                if ip_resp.status_code != 200:
                    return None
                try:
                    exit_ip = str(ip_resp.json().get("ip") or "").strip()
                except ValueError:
                    exit_ip = ip_resp.text.strip()
                if not exit_ip:
                    return None
                latency_ms = (time.perf_counter() - started) * 1000.0
                site_status = 0
                if cfg.get("target_url") and not cfg.get("skip_target"):
                    try:
                        site = await client.get(str(cfg["target_url"]))
                        site_status = site.status_code
                    except Exception:  # noqa: BLE001
                        return None
                    if site_status >= 400:
                        # 403 from a Cloudflare-fronted origin means "this proxy is blocked";
                        # the pipeline would get the same wall on /api/*.
                        return None
        except Exception:  # noqa: BLE001 - any failure mode means "not usable", including
            # socksio.ProtocolError from a proxy that speaks garbage instead of SOCKS5.
            return None
        if latency_ms > float(cfg["max_latency_ms"]):
            return None
        parts = urlsplit(spec)
        return {
            "id": endpoint_id(spec),
            "scheme": "socks5" if parts.scheme.startswith("socks") else "http",
            "host": parts.hostname,
            "port": parts.port,
            "username": parts.username,
            "password": parts.password,
            "exit_ip": exit_ip,
            "latency_ms": round(latency_ms, 1),
            "target_status": site_status,
            "source": "probe",
        }


async def _check_all(specs: list[str], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    timeout = float(cfg["timeout_s"])
    sem = asyncio.Semaphore(int(cfg["concurrency"]))

    def factory(spec: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            proxy=spec,
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": UA},
            trust_env=False,
        )

    tasks = [probe_one(factory, spec, cfg, sem) for spec in specs]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return [row for row in results if isinstance(row, dict)]


def cmd_check(args: argparse.Namespace) -> int:
    doc = load_config()
    cfg = validation_cfg(doc)
    if args.timeout:
        cfg["timeout_s"] = args.timeout
    if args.concurrency:
        cfg["concurrency"] = args.concurrency
    if args.skip_target:
        cfg["skip_target"] = True
    specs = read_raw()
    if args.file:
        specs = [s for s in (normalize(line) for line in Path(args.file).read_text().splitlines()) if s]
    if not specs:
        print("no candidates: run `fetch` first or pass --file", file=sys.stderr)
        return 2
    if args.limit and len(specs) > args.limit:
        specs = random.sample(specs, args.limit)
    print(f"probing {len(specs)} candidate(s), concurrency={cfg['concurrency']}, timeout={cfg['timeout_s']}s")
    rows = asyncio.run(_check_all(specs, cfg))
    if not rows:
        print("nothing survived: every candidate failed the exit-IP or target gate", file=sys.stderr)
        return 2

    # One endpoint per exit IP keeps every attempt on a *different* quota bucket.
    best: dict[str, dict[str, Any]] = {}
    for row in rows:
        current = best.get(row["exit_ip"])
        if current is None or (row["latency_ms"] or 1e9) < (current["latency_ms"] or 1e9):
            best[row["exit_ip"]] = row
    keep = int(args.keep or cfg["keep"])
    ordered = sorted(best.values(), key=lambda r: r["latency_ms"] or 1e9)[:keep]
    payload = {
        "version": 1,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "gate": "ip-only" if cfg.get("skip_target") else "ip+target",
        "endpoints": ordered,
        "stats": {"candidates": len(specs), "alive": len(rows), "distinct_exit_ips": len(best)},
    }
    # A pool validated without the vendor gate must not overwrite the production pool file.
    target = RAW_FILE.with_name("proxies.iponly.json") if cfg.get("skip_target") else POOL_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"kept {len(ordered)} endpoint(s) from {len(rows)} alive / {len(specs)} tried -> {target.relative_to(ROOT)}")
    for row in ordered[:10]:
        print(f"  {row['scheme']}://{row['host']}:{row['port']:<6} exit={row['exit_ip']:<16} {row['latency_ms']:>7.0f} ms")
    return 0


# -- inspection ------------------------------------------------------------------


def load_pool() -> dict[str, Any]:
    if not POOL_FILE.exists():
        return {"version": 1, "endpoints": []}
    try:
        return json.loads(POOL_FILE.read_text(encoding="utf-8"))
    except ValueError:
        return {"version": 1, "endpoints": []}


def cmd_stats(args: argparse.Namespace) -> int:
    pool = load_pool()
    rows = pool.get("endpoints") or []
    print(f"pool file : {POOL_FILE} ({len(rows)} endpoint(s), updated {pool.get('updated_at', 'never')})")
    raw = read_raw()
    print(f"raw file  : {RAW_FILE} ({len(raw)} candidate(s))")
    if not rows:
        print("no live endpoints: run `fetch` then `check`")
        return 0
    ips = {r.get("exit_ip") for r in rows}
    print(f"distinct exit IP(s): {len(ips)}")
    for row in rows:
        print(
            f"  {row.get('id', '?'):<28} {row.get('scheme')}://{row.get('host')}:{row.get('port')}"
            f"  exit={row.get('exit_ip', '?'):<16} {row.get('latency_ms', 0):>7.0f} ms"
        )
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    doc = load_config()
    cfg = validation_cfg(doc)
    spec = normalize(args.proxy)
    if not spec:
        print(f"cannot parse {args.proxy!r}", file=sys.stderr)
        return 3
    rows = asyncio.run(_check_all([spec], cfg))
    if not rows:
        print(f"{spec}: dead (exit-IP gate or target gate failed)")
        return 2
    print(json.dumps(rows[0], indent=2))
    return 0


def cmd_rotate_demo(args: argparse.Namespace) -> int:
    """Prove rotation: N endpoints, N different exit IPs."""
    doc = load_config()
    cfg = validation_cfg(doc)
    rows = (load_pool().get("endpoints") or [])[: args.count]
    if not rows:
        print("empty pool; run `check` first", file=sys.stderr)
        return 2
    specs = [f"{r['scheme']}://{r['host']}:{r['port']}" for r in rows]
    alive = asyncio.run(_check_all(specs, cfg))
    ips = [row["exit_ip"] for row in alive]
    for row in alive:
        print(f"  {row['scheme']}://{row['host']}:{row['port']} -> {row['exit_ip']} ({row['latency_ms']:.0f} ms)")
    print(f"distinct egress IPs: {len(set(ips))} / {len(specs)} endpoints probed")
    return 0 if len(set(ips)) == len(ips) and ips else 2


def cmd_prune(args: argparse.Namespace) -> int:
    pool = load_pool()
    rows = pool.get("endpoints") or []
    try:
        updated = time.mktime(time.strptime(str(pool.get("updated_at")), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        updated = 0.0
    age_hours = (time.time() - updated) / 3600.0 if updated else float("inf")
    if age_hours > args.max_age_hours:
        print(f"pool is {age_hours:.1f}h old (cutoff {args.max_age_hours}h): run `check` again")
        return 2
    kept = [r for r in rows if r.get("latency_ms") and r.get("exit_ip")]
    pool["endpoints"] = kept
    POOL_FILE.write_text(json.dumps(pool, indent=2), encoding="utf-8")
    print(f"kept {len(kept)} endpoint(s)")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    rows = load_pool().get("endpoints") or []
    if args.format == "env":
        value = ",".join(f"{r['scheme']}://{r['host']}:{r['port']}" for r in rows)
        print(value)
    elif args.format == "yaml":
        print(yaml.safe_dump({"pool": {"inline": [
            {"id": r.get("id"), "scheme": r.get("scheme"), "host": r.get("host"), "port": r.get("port")}
            for r in rows
        ]}}, sort_keys=False).strip())
    else:
        print(json.dumps(rows, indent=2))
    return 0


# -- cli ------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Egress proxy pool maintenance")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("fetch", help="pull configured public sources into .recon/proxies.raw.txt")

    check = sub.add_parser("check", help="probe candidates and write .recon/proxies.json")
    check.add_argument("--limit", type=int, default=300, help="random sample size (0 = all)")
    check.add_argument("--keep", type=int, default=0, help="max endpoints to keep")
    check.add_argument("--concurrency", type=int, default=0)
    check.add_argument("--timeout", type=float, default=0.0)
    check.add_argument("--file", help="probe this file instead of the raw pool")
    check.add_argument(
        "--skip-target",
        action="store_true",
        help="skip the vendor-reachability gate (measures raw exit-IP availability only)",
    )

    sub.add_parser("stats", help="show the current pool")

    probe = sub.add_parser("probe", help="validate a single proxy")
    probe.add_argument("proxy")

    demo = sub.add_parser("rotate-demo", help="prove N endpoints give N exit IPs")
    demo.add_argument("--count", type=int, default=3)

    prune = sub.add_parser("prune", help="drop stale rows")
    prune.add_argument("--max-age-hours", type=float, default=12.0)

    export = sub.add_parser("export", help="dump the pool")
    export.add_argument("--format", choices=["json", "env", "yaml"], default="json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "fetch": cmd_fetch,
        "check": cmd_check,
        "stats": cmd_stats,
        "probe": cmd_probe,
        "rotate-demo": cmd_rotate_demo,
        "prune": cmd_prune,
        "export": cmd_export,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
