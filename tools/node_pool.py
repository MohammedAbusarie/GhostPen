"""Free TCP-tunnel node pool: public subscription lists → local SOCKS5 endpoints → pool file.

Why this exists
---------------
Public HTTP/SOCKS proxy lists are dead ends on a restrictive ISP (measured: 0 of 80 alive), and
Cloudflare WARP / WireGuard cannot even complete a handshake when UDP is blocked. What *does* get
through is a TLS connection to port 443. Free VLESS/Trojan/VMess nodes — the ones distributed as
public subscription lists — are exactly that: a TCP/TLS tunnel whose exit IP is not yours.

`sing-box` is the engine: one process, one SOCKS inbound per node, one route rule per pair. This
tool installs it, parses subscriptions, writes the config, starts the process, probes every local
endpoint for its exit IP, and merges whatever works into `.recon/proxies.json` — the file
`src/aesp/net/egress.py` already rotates through.

Commands (repo root):

    python tools/node_pool.py install                       # sing-box into .recon/bin
    python tools/node_pool.py fetch --limit 40              # subscriptions -> .recon/nodes.json
    python tools/node_pool.py start --count 20              # config + process (SOCKS 26000+)
    python tools/node_pool.py sync                          # probe + merge into proxies.json
    python tools/node_pool.py status
    python tools/node_pool.py stop

Sources are data, not code: edit `sources` in config/egress.yaml (`nodes:` block).
Exit codes: 0 ok, 2 nothing usable, 3 configuration/environment problem.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

IS_WIN = os.name == "nt"
EXE = ".exe" if IS_WIN else ""
BIN_DIR = ROOT / ".recon" / "bin"
SING_BOX = BIN_DIR / f"sing-box{EXE}"
NODE_DIR = ROOT / ".recon" / "nodes"
NODES_FILE = NODE_DIR / "nodes.json"
CONFIG_FILE = NODE_DIR / "singbox.json"
PIDS_FILE = NODE_DIR / "pids.json"
POOL_FILE = ROOT / ".recon" / "proxies.json"
EGRESS_CFG = ROOT / "config" / "egress.yaml"
SINGBOX_API = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"

DEFAULT_SOURCES = [
    "https://raw.githubusercontent.com/ALIILAPRO/v2rayNG-Config/main/server.txt",
    "https://raw.githubusercontent.com/ermaozi/get_subscribe/main/subscribe/v2ray.txt",
    "https://raw.githubusercontent.com/mahdibland/ShadowsocksAggregator/master/EternityAir.txt",
    "https://raw.githubusercontent.com/peasoft/NoMoreWalls/master/list.txt",
]


def _say(message: str) -> None:
    print(message, flush=True)


# -- install --------------------------------------------------------------------


def platform_tag() -> tuple[str, str]:
    """Map this interpreter's platform onto a sing-box release asset fragment."""
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
    if IS_WIN:
        return f"windows-{arch}", ".zip"
    if sys.platform == "darwin":
        return f"darwin-{arch}", ".tar.gz"
    return f"linux-{arch}", ".tar.gz"


def has_socks_support() -> bool:
    """httpx needs ``socksio`` for socks5:// endpoints; without it every node looks dead."""
    try:
        import socksio  # noqa: F401

        return True
    except ImportError:
        return False


def socks_hint() -> str:
    return (
        'socks5 support missing: install it with  python -m pip install "httpx[socks]"  '
        "(or drop the socksio wheel into site-packages, which is how this repo's venv was fixed)"
    )


def cmd_install(args: argparse.Namespace) -> int:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    target = SING_BOX
    if target.exists() and not args.force:
        _say(f"sing-box already present: {target.relative_to(ROOT)} ({platform_tag()[0]})")
        return 0
    fragment, extension = platform_tag()
    with httpx.Client(timeout=120, follow_redirects=True, headers={"User-Agent": "ghostpen-nodes"}) as client:
        release = client.get(SINGBOX_API).json()
        asset = next(
            (
                a
                for a in release.get("assets", [])
                if fragment in a["name"]
                and a["name"].endswith(extension)
                and "musl" not in a["name"]
                and "glibc" not in a["name"]
            ),
            None,
        )
        if asset is None:
            names = [a["name"] for a in release.get("assets", []) if a["name"].endswith(extension)]
            _say(f"no asset matching {fragment}{extension}; available: {names[:6]}")
            return 3
        blob = client.get(asset["browser_download_url"]).content
    archive = BIN_DIR / f"sing-box{extension}"
    archive.write_bytes(blob)
    member_name = f"sing-box{EXE}"
    if extension == ".zip":
        with zipfile.ZipFile(archive) as zf:
            member = next((m for m in zf.namelist() if m.endswith(member_name)), None)
            if member is None:
                _say(f"{asset['name']} has no {member_name}")
                return 3
            with zf.open(member) as src, target.open("wb") as dst:
                dst.write(src.read())
    else:
        with tarfile.open(archive) as tf:
            member = next((m for m in tf.getmembers() if m.name.endswith(f"/{member_name}")), None)
            if member is None:
                _say(f"{asset['name']} has no {member_name}")
                return 3
            extracted = tf.extractfile(member)
            if extracted is None:
                _say("archive member is not a file")
                return 3
            target.write_bytes(extracted.read())
    target.chmod(0o755)
    _say(f"sing-box {release.get('tag_name')} ({asset['name']}) -> {target.relative_to(ROOT)}")
    return 0


# -- subscriptions ---------------------------------------------------------------


def _b64(value: str) -> str:
    text = value.strip().replace("-", "+").replace("_", "/")
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""


def _pick_tls(params: dict[str, str], host: str) -> dict[str, Any]:
    security = params.get("security", "tls")
    if security == "reality":
        return {
            "enabled": True,
            "server_name": params.get("sni") or host,
            "utls": {"enabled": True, "fingerprint": params.get("fp") or "chrome"},
            "reality": {"enabled": True, "public_key": params.get("pbk", ""), "short_id": params.get("sid", "")},
        }
    if security in ("tls", "xtls"):
        tls: dict[str, Any] = {"enabled": True, "server_name": params.get("sni") or host}
        if params.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": params["fp"]}
        if params.get("alpn"):
            tls["alpn"] = [a for a in params["alpn"].split(",") if a]
        return tls
    return {"enabled": False}


def _transport(params: dict[str, str]) -> dict[str, Any] | None:
    kind = params.get("type", "tcp")
    if kind in ("ws", "httpupgrade"):
        path = unquote(params.get("path", "/")) or "/"
        host = params.get("host") or params.get("sni") or ""
        transport: dict[str, Any] = {"type": kind, "path": path}
        if host:
            transport["headers"] = {"Host": host}
        return transport
    if kind == "grpc":
        return {"type": "grpc", "service_name": params.get("serviceName", "")}
    if kind in ("tcp", "raw", ""):
        return None
    return None


def parse_uri(uri: str) -> dict[str, Any] | None:
    """vless:// / trojan:// / vmess:// → a sing-box outbound, or None when unsupported."""
    uri = uri.strip()
    if uri.startswith("vless://"):
        parts = urlsplit(uri)
        params = {k: v[0] for k, v in parse_qs(parts.query).items()}
        host = parts.hostname or ""
        if not host or not parts.port or not parts.username:
            return None
        out: dict[str, Any] = {
            "type": "vless",
            "tag": "",
            "server": host,
            "server_port": parts.port,
            "uuid": parts.username,
            "tls": _pick_tls(params, host),
        }
        flow = params.get("flow")
        if flow:
            # sing-box only speaks the plain vision flow; xray-only variants
            # (xtls-rprx-vision-udp443, ...) make sing-box refuse to start at all.
            if flow != "xtls-rprx-vision":
                return None
            out["flow"] = flow
        transport = _transport(params)
        if transport:
            out["transport"] = transport
        return out
    if uri.startswith("trojan://"):
        parts = urlsplit(uri)
        params = {k: v[0] for k, v in parse_qs(parts.query).items()}
        host = parts.hostname or ""
        if not host or not parts.port or not parts.username:
            return None
        out = {
            "type": "trojan",
            "tag": "",
            "server": host,
            "server_port": parts.port,
            "password": unquote(parts.username),
            "tls": _pick_tls(params, host),
        }
        transport = _transport(params)
        if transport:
            out["transport"] = transport
        return out
    if uri.startswith("vmess://"):
        payload = _b64(uri[len("vmess://") :])
        try:
            row = json.loads(payload)
        except ValueError:
            return None
        host = str(row.get("add") or "")
        port = int(row.get("port") or 0)
        if not host or not port:
            return None
        out = {
            "type": "vmess",
            "tag": "",
            "server": host,
            "server_port": port,
            "uuid": str(row.get("id") or ""),
            "security": str(row.get("scy") or "auto"),
            "alter_id": int(row.get("aid") or 0),
        }
        tls_on = str(row.get("tls") or "") == "tls"
        if tls_on:
            tls: dict[str, Any] = {"enabled": True, "server_name": str(row.get("sni") or row.get("host") or host)}
            if row.get("fp"):
                tls["utls"] = {"enabled": True, "fingerprint": str(row["fp"])}
            out["tls"] = tls
        net = str(row.get("net") or "tcp")
        if net == "ws":
            out["transport"] = {
                "type": "ws",
                "path": str(row.get("path") or "/"),
                "headers": {"Host": str(row.get("host") or host)},
            }
        elif net == "grpc":
            out["transport"] = {"type": "grpc", "service_name": str(row.get("path") or "")}
        return out
    return None


def load_sources() -> list[str]:
    if EGRESS_CFG.exists():
        doc = yaml.safe_load(EGRESS_CFG.read_text(encoding="utf-8")) or {}
        nodes = doc.get("nodes") or {}
        if isinstance(nodes, list) and nodes:
            return [str(x) for x in nodes]
        if isinstance(nodes, dict) and nodes.get("sources"):
            return [str(x) for x in nodes["sources"]]
    return DEFAULT_SOURCES


def cmd_fetch(args: argparse.Namespace) -> int:
    NODE_DIR.mkdir(parents=True, exist_ok=True)
    sources = load_sources()
    # Diversity beats volume: exit IPs cluster by hoster, so take a quota from *each* feed
    # instead of draining the first one that answers.
    per_source = args.per_source or max(1, args.limit // max(1, len(sources)))
    seen: dict[str, dict[str, Any]] = {}
    per_source_counts: dict[str, int] = {}
    with httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "ghostpen-nodes"}) as client:
        for url in sources:
            label = url.split("/")[4] if "/" in url else url
            try:
                resp = client.get(url)
            except httpx.HTTPError as exc:
                _say(f"  ! {label}: {type(exc).__name__}")
                continue
            if resp.status_code >= 400:
                _say(f"  ! {label}: HTTP {resp.status_code}")
                continue
            body = resp.text
            if not any(scheme in body for scheme in ("vless://", "trojan://", "vmess://")):
                body = _b64(body) or body
            accepted = 0
            for line in body.splitlines():
                node = parse_uri(line.strip())
                if node is None:
                    continue
                key = f"{node['type']}:{node['server']}:{node['server_port']}"
                if key in seen:
                    continue
                seen[key] = node
                accepted += 1
                if accepted >= per_source:
                    break
            per_source_counts[label] = accepted
            _say(f"  + {label}: {accepted} node(s)")
    if not seen:
        _say("no parsable nodes; check the subscription URLs in config/egress.yaml (nodes:)")
        return 2
    NODES_FILE.write_text(json.dumps(list(seen.values()), indent=2), encoding="utf-8")
    stored = len(seen)
    _say(f"stored {stored} node(s) from {sum(1 for n in per_source_counts.values() if n)} source(s) -> {NODES_FILE.relative_to(ROOT)}")
    return 0


# -- sing-box config -------------------------------------------------------------


def _load_nodes() -> list[dict[str, Any]]:
    if not NODES_FILE.exists():
        return []
    try:
        rows = json.loads(NODES_FILE.read_text(encoding="utf-8"))
    except ValueError:
        return []
    return [r for r in rows if isinstance(r, dict)]


def build_config(nodes: list[dict[str, Any]], base_port: int) -> dict[str, Any]:
    inbounds: list[dict[str, Any]] = []
    outbounds: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    usable = [n for n in nodes if _node_supported(n)]
    for index, node in enumerate(usable):
        port = base_port + index
        in_tag, out_tag = f"in-{index}", f"out-{index}"
        inbounds.append({"type": "socks", "tag": in_tag, "listen": "127.0.0.1", "listen_port": port})
        outbounds.append({**node, "tag": out_tag})
        rules.append({"inbound": [in_tag], "outbound": out_tag})
    outbounds.append({"type": "direct", "tag": "direct"})
    return {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules},
    }


def _node_supported(node: dict[str, Any]) -> bool:
    """Guard the config: one unsupported field makes sing-box exit instead of failing that node."""
    flow = node.get("flow")
    if flow and flow != "xtls-rprx-vision":
        return False
    transport = node.get("transport") or {}
    return transport.get("type") in (None, "", "ws", "httpupgrade", "grpc")


def cmd_start(args: argparse.Namespace) -> int:
    if not has_socks_support():
        _say(socks_hint())
        return 3
    if not SING_BOX.exists():
        _say(f"sing-box missing ({SING_BOX.relative_to(ROOT)}); run `install`")
        return 3
    nodes = _load_nodes()
    if not nodes:
        _say("no nodes; run `fetch`")
        return 3
    chosen = nodes[: args.count]
    config = build_config(chosen, args.base_port)
    NODE_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(config, indent=2), encoding="utf-8")
    cmd_stop(args)
    log = NODE_DIR / "singbox.log"
    spawn: dict[str, Any] = {}
    if IS_WIN:
        spawn["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        spawn["start_new_session"] = True
    with log.open("a", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            [str(SING_BOX), "run", "-c", str(CONFIG_FILE)],
            cwd=str(ROOT),
            stdout=fh,
            stderr=subprocess.STDOUT,
            **spawn,
        )
    PIDS_FILE.write_text(json.dumps({"singbox": proc.pid, "base_port": args.base_port,
                                     "count": len(chosen)}, indent=2), encoding="utf-8")
    time.sleep(3)
    if proc.poll() is not None:
        tail = log.read_text(encoding="utf-8", errors="ignore").splitlines()[-6:]
        _say("sing-box exited immediately:")
        for line in tail:
            _say("  " + line[:160])
        return 3
    port_note = f"127.0.0.1:{args.base_port}..{args.base_port + len(chosen) - 1}"
    _say(f"sing-box pid={proc.pid} with {len(chosen)} node(s), SOCKS5 on {port_note}")
    return cmd_status(args)


def cmd_stop(args: argparse.Namespace) -> int:
    if not PIDS_FILE.exists():
        return 0
    try:
        info = json.loads(PIDS_FILE.read_text(encoding="utf-8"))
    except ValueError:
        return 0
    pid = info.get("singbox")
    if pid:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=30)
        else:
            try:
                os.kill(int(pid), 15)
            except OSError:
                pass
        _say(f"stopped sing-box (pid {pid})")
    PIDS_FILE.unlink(missing_ok=True)
    return 0


# -- probing --------------------------------------------------------------------


def probe(endpoint: str, timeout: float = 12.0, target: str | None = None) -> dict[str, Any] | None:
    started = time.perf_counter()
    try:
        with httpx.Client(proxy=endpoint, timeout=timeout, trust_env=False, follow_redirects=False) as client:
            ip_resp = client.get("https://api.ipify.org?format=json")
            if ip_resp.status_code != 200:
                return None
            exit_ip = str(ip_resp.json().get("ip") or "")
            latency = (time.perf_counter() - started) * 1000.0
            target_status = 0
            if target:
                site = client.get(target)
                target_status = site.status_code
                if site.status_code >= 400:
                    return None
    except Exception:  # noqa: BLE001
        return None
    if not exit_ip:
        return None
    return {"exit_ip": exit_ip, "latency_ms": round(latency, 1), "target_status": target_status}


def _ports() -> tuple[int, int]:
    if PIDS_FILE.exists():
        try:
            info = json.loads(PIDS_FILE.read_text(encoding="utf-8"))
            return int(info.get("base_port", 26000)), int(info.get("count", 0))
        except ValueError:
            pass
    return 26000, 0


def _probe_all(
    base: int,
    count: int,
    *,
    timeout: float = 12.0,
    target: str | None = None,
    workers: int = 16,
) -> list[tuple[int, dict[str, Any] | None]]:
    """Probe every local SOCKS port concurrently; dead nodes fail fast instead of serially."""
    from concurrent.futures import ThreadPoolExecutor

    def one(index: int) -> tuple[int, dict[str, Any] | None]:
        return index, probe(f"socks5://127.0.0.1:{base + index}", timeout=timeout, target=target)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(one, range(count)))


def cmd_status(args: argparse.Namespace) -> int:
    if not has_socks_support():
        _say(socks_hint())
        return 3
    base, count = _ports()
    if not count:
        _say("sing-box not running")
        return 0
    results = _probe_all(base, count, workers=int(getattr(args, "workers", 16) or 16))
    rows = [
        {
            "endpoint": f"socks5://127.0.0.1:{base + index}",
            "exit_ip": (info or {}).get("exit_ip"),
            "latency_ms": (info or {}).get("latency_ms"),
        }
        for index, info in results
    ]
    alive = [r for r in rows if r["exit_ip"]]
    for row in rows:
        _say(f"  {row['endpoint']:<28} -> {row['exit_ip'] or 'dead'}")
    _say(f"alive {len(alive)}/{len(rows)}, distinct exit IPs {len({r['exit_ip'] for r in alive})}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    if not has_socks_support():
        _say(socks_hint())
        return 3
    base, count = _ports()
    if not count:
        _say("sing-box not running; run `start`")
        return 2
    target = args.target or None
    results = _probe_all(base, count, timeout=args.timeout, target=target, workers=args.workers)
    rows: list[dict[str, Any]] = []
    for index, info in results:
        if info is None:
            continue
        rows.append(
            {
                "id": f"node-{index:02d}",
                "scheme": "socks5",
                "host": "127.0.0.1",
                "port": base + index,
                "label": "free-node",
                "source": "node_pool",
                "exit_ip": info["exit_ip"],
                "latency_ms": info["latency_ms"],
            }
        )
    if not rows:
        _say("no node answered the exit-IP probe")
        return 2
    pool: dict[str, Any] = {"version": 1, "endpoints": []}
    if POOL_FILE.exists():
        try:
            pool = json.loads(POOL_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pool = {"version": 1, "endpoints": []}
    kept = [r for r in pool.get("endpoints") or [] if not str(r.get("id", "")).startswith("node-")]
    pool["endpoints"] = sorted(rows, key=lambda r: r["latency_ms"]) + kept
    pool["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pool.setdefault("stats", {})
    pool["stats"]["node_alive"] = len(rows)
    pool["stats"]["node_distinct_exit_ips"] = len({r["exit_ip"] for r in rows})
    POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
    POOL_FILE.write_text(json.dumps(pool, indent=2), encoding="utf-8")
    _say(
        f"merged {len(rows)} node endpoint(s), {len({r['exit_ip'] for r in rows})} distinct exit IP(s) "
        f"-> {POOL_FILE.relative_to(ROOT)}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Free TCP-tunnel node pool via sing-box")
    sub = parser.add_subparsers(dest="command", required=True)
    install = sub.add_parser("install", help="download sing-box")
    install.add_argument("--force", action="store_true")
    fetch = sub.add_parser("fetch", help="pull subscription lists and parse nodes")
    fetch.add_argument("--limit", type=int, default=80, help="total nodes to keep")
    fetch.add_argument("--per-source", type=int, default=0, help="quota per feed (default: limit / feeds)")
    start = sub.add_parser("start", help="write config and launch sing-box")
    start.add_argument("--count", type=int, default=20)
    start.add_argument("--base-port", type=int, default=26000)
    start.add_argument("--workers", type=int, default=16)
    sub.add_parser("stop", help="stop sing-box")
    status = sub.add_parser("status", help="probe local SOCKS endpoints")
    status.add_argument("--workers", type=int, default=16)
    sync = sub.add_parser("sync", help="probe and merge into .recon/proxies.json")
    sync.add_argument("--timeout", type=float, default=15.0)
    sync.add_argument("--workers", type=int, default=16)
    sync.add_argument("--target", default="", help="also require this URL to answer (e.g. the vendor site)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    os.makedirs(NODE_DIR, exist_ok=True)
    handlers = {
        "install": cmd_install,
        "fetch": cmd_fetch,
        "start": cmd_start,
        "stop": cmd_stop,
        "status": cmd_status,
        "sync": cmd_sync,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
