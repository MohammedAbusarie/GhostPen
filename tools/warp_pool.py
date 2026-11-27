"""Free Cloudflare WARP endpoints as local HTTP/SOCKS5 proxies (wireproxy + wgcf).

Why WARP
--------
WARP is free, unlimited and scriptable: ``wgcf`` registers a real WireGuard device for a free
account, and ``wireproxy`` exposes it as a *local* proxy without installing a TUN driver. Each
registration is an independent device, so a pool of them gives the pipeline several egress
endpoints that are stable over time (unlike scraped public proxies).

Honest caveat, verified with ``sync``: WARP egress addresses come from the nearest Cloudflare
colo and are heavily shared. Two profiles registered from the same city often report the *same*
exit IP, which means they share the same per-IP quota bucket. Use WARP as a stable baseline
(moving you off your own line) and use ``tools/proxy_pool.py check`` to add genuinely distinct
exit IPs on top. ``sync`` prints the distinct-IP count so you can see the real diversity.

Commands (from the repo root):

    python tools/warp_pool.py install                 # download wgcf + wireproxy into .recon/bin
    python tools/warp_pool.py register --count 3      # create profiles + wireproxy configs
    python tools/warp_pool.py start                   # launch one wireproxy per profile
    python tools/warp_pool.py sync                    # probe them, merge into .recon/proxies.json
    python tools/warp_pool.py status
    python tools/warp_pool.py stop

Ports: profile *i* gets SOCKS5 on ``--base-port + 2*i`` and HTTP on ``--base-port + 2*i + 1``.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

IS_WIN = os.name == "nt"
EXE = ".exe" if IS_WIN else ""
BIN_DIR = ROOT / ".recon" / "bin"
WARP_DIR = ROOT / ".recon" / "warp"
POOL_FILE = ROOT / ".recon" / "proxies.json"
PIDS_FILE = WARP_DIR / "pids.json"
WGCF_API = "https://api.github.com/repos/ViRb3/wgcf/releases/latest"
WIREPROXY_API = "https://api.github.com/repos/windtf/wireproxy/releases/latest"


def _arch() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)


def platform_tag() -> tuple[str, str]:
    """(wgcf asset suffix, wireproxy asset suffix) for this interpreter's platform."""
    arch = _arch()
    if IS_WIN:
        return f"windows_{arch}.exe", f"windows_{arch}.tar.gz"
    if sys.platform == "darwin":
        return f"darwin_{arch}", f"darwin_{arch}.tar.gz"
    return f"linux_{arch}", f"linux_{arch}.tar.gz"


def _say(message: str) -> None:
    print(message, flush=True)


def _http() -> httpx.Client:
    return httpx.Client(timeout=60.0, follow_redirects=True, headers={"User-Agent": "ghostpen-warp"})


def _download(url: str, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.stat().st_size > 0:
        return target
    with _http() as client, client.stream("GET", url) as resp:
        resp.raise_for_status()
        with target.open("wb") as fh:
            for chunk in resp.iter_bytes():
                fh.write(chunk)
    return target


def cmd_install(args: argparse.Namespace) -> int:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    wgcf_suffix, wire_suffix = platform_tag()
    with _http() as client:
        wgcf_release = client.get(WGCF_API).json()
        wire_release = client.get(WIREPROXY_API).json()

    wgcf_asset = next((a for a in wgcf_release.get("assets", []) if a["name"].endswith(wgcf_suffix)), None)
    if not wgcf_asset:
        _say(f"wgcf: no asset for {wgcf_suffix}")
        return 3
    wgcf_exe = _download(wgcf_asset["browser_download_url"], BIN_DIR / f"wgcf{EXE}")
    wgcf_exe.chmod(0o755)
    _say(f"wgcf      {wgcf_release.get('tag_name')} -> {wgcf_exe.relative_to(ROOT)}")

    wire_asset = next(
        (a for a in wire_release.get("assets", []) if a["name"].endswith(wire_suffix)),
        None,
    )
    if not wire_asset:
        _say(f"wireproxy: no asset for {wire_suffix}")
        return 3
    archive = _download(wire_asset["browser_download_url"], BIN_DIR / "wireproxy.tar.gz")
    with tarfile.open(archive) as tar:
        wanted = f"wireproxy{EXE}"
        member = next((m for m in tar.getmembers() if m.name.endswith(wanted)), None)
        if member is None:
            _say(f"wireproxy: archive has no {wanted}")
            return 3
        member.name = wanted
        tar.extract(member, path=BIN_DIR)  # noqa: S202 - archive is a pinned upstream release
    (BIN_DIR / wanted).chmod(0o755)
    _say(f"wireproxy {wire_release.get('tag_name')} -> {(BIN_DIR / wanted).relative_to(ROOT)}")
    _verify_binaries()
    return 0


def _verify_binaries() -> None:
    for name in (f"wgcf{EXE}", f"wireproxy{EXE}"):
        if not (BIN_DIR / name).exists():
            raise SystemExit(f"missing {BIN_DIR / name}; run `python tools/warp_pool.py install`")


def _run(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd or WARP_DIR), capture_output=True, text=True, timeout=120)


def cmd_register(args: argparse.Namespace) -> int:
    _verify_binaries()
    WARP_DIR.mkdir(parents=True, exist_ok=True)
    wgcf = str(BIN_DIR / f"wgcf{EXE}")
    for index in range(args.count):
        account = WARP_DIR / f"account-{index}.toml"
        profile = WARP_DIR / f"profile-{index}.conf"
        if not account.exists():
            reg = _run([wgcf, "register", "--accept-tos", "--config", str(account)])
            if reg.returncode != 0:
                _say(f"profile {index}: register failed: {reg.stderr.strip()[:300]}")
                continue
        if not profile.exists():
            gen = _run([wgcf, "generate", "--config", str(account), "--profile", str(profile)])
            if gen.returncode != 0:
                _say(f"profile {index}: generate failed: {gen.stderr.strip()[:300]}")
                continue
        socks_port = args.base_port + 2 * index
        http_port = socks_port + 1
        body = profile.read_text(encoding="utf-8")
        body = re.sub(r"^\[Socks5\][\s\S]*$", "", body, flags=re.MULTILINE).rstrip()
        body += (
            "\n\n# added by tools/warp_pool.py\n"
            f"[Socks5]\nBindAddress = 127.0.0.1:{socks_port}\n\n"
            f"[http]\nBindAddress = 127.0.0.1:{http_port}\n"
        )
        (WARP_DIR / f"wireproxy-{index}.conf").write_text(body, encoding="utf-8")
        _say(f"profile {index}: socks5://127.0.0.1:{socks_port}  http://127.0.0.1:{http_port}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    _verify_binaries()
    configs = sorted(WARP_DIR.glob("wireproxy-*.conf"))
    if not configs:
        _say("no profiles; run `register` first")
        return 3
    pids: dict[str, int] = {}
    for config in configs:
        log = config.with_suffix(".log")
        spawn: dict[str, Any] = (
            {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
            if IS_WIN
            else {"start_new_session": True}
        )
        with log.open("a", encoding="utf-8") as fh:
            proc = subprocess.Popen(
                [str(BIN_DIR / f"wireproxy{EXE}"), "-c", str(config)],
                cwd=str(WARP_DIR),
                stdout=fh,
                stderr=subprocess.STDOUT,
                **spawn,
            )
        pids[config.stem] = proc.pid
        _say(f"started {config.stem} pid={proc.pid} log={log.relative_to(ROOT)}")
    PIDS_FILE.write_text(json.dumps(pids, indent=2), encoding="utf-8")
    time.sleep(3)
    return cmd_status(args)


def _kill(pid: int) -> None:
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=30)
        return
    try:
        os.kill(pid, 15)
    except OSError:
        pass


def cmd_stop(args: argparse.Namespace) -> int:
    if not PIDS_FILE.exists():
        _say("no recorded pids")
        return 0
    pids = json.loads(PIDS_FILE.read_text(encoding="utf-8"))
    for name, pid in pids.items():
        try:
            _kill(int(pid))
            _say(f"stopped {name} (pid {pid})")
        except (OSError, subprocess.SubprocessError) as exc:
            _say(f"{name}: {exc}")
    PIDS_FILE.unlink(missing_ok=True)
    return 0


def _probe(endpoint: str) -> dict[str, Any] | None:
    try:
        with httpx.Client(proxy=endpoint, timeout=20.0, trust_env=False) as client:
            resp = client.get("https://api.ipify.org?format=json")
            if resp.status_code != 200:
                return None
            return {"endpoint": endpoint, "exit_ip": str(resp.json().get("ip") or "")}
    except (httpx.HTTPError, OSError, ValueError):
        return None


def cmd_status(args: argparse.Namespace) -> int:
    pids = json.loads(PIDS_FILE.read_text(encoding="utf-8")) if PIDS_FILE.exists() else {}
    rows: list[dict[str, Any]] = []
    for config in sorted(WARP_DIR.glob("wireproxy-*.conf")):
        text = config.read_text(encoding="utf-8")
        socks = re.search(r"\[Socks5\][^[]*?BindAddress\s*=\s*127\.0\.0\.1:(\d+)", text, re.S)
        http = re.search(r"\[http\][^[]*?BindAddress\s*=\s*127\.0\.0\.1:(\d+)", text, re.S)
        entries = []
        if socks:
            entries.append(f"socks5://127.0.0.1:{socks.group(1)}")
        if http:
            entries.append(f"http://127.0.0.1:{http.group(1)}")
        for endpoint in entries:
            probe = _probe(endpoint)
            rows.append(
                {
                    "profile": config.stem,
                    "pid": pids.get(config.stem),
                    "endpoint": endpoint,
                    "exit_ip": (probe or {}).get("exit_ip"),
                }
            )
    if not rows:
        _say("no wireproxy configs; run `register` then `start`")
        return 0
    for row in rows:
        state = row["exit_ip"] or "dead"
        _say(f"  {row['profile']:<14} {row['endpoint']:<28} pid={row['pid']}  -> {state}")
    _say(f"distinct exit IPs: {len({r['exit_ip'] for r in rows if r['exit_ip']})} / {len(rows)} endpoint(s)")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """Probe every live WARP endpoint and merge it into the pool file the pipeline reads."""
    rows: list[dict[str, Any]] = []
    for config in sorted(WARP_DIR.glob("wireproxy-*.conf")):
        text = config.read_text(encoding="utf-8")
        index = config.stem.split("-")[-1]
        for scheme, pattern in (
            ("socks5", r"\[Socks5\][^[]*?BindAddress\s*=\s*127\.0\.0\.1:(\d+)"),
            ("http", r"\[http\][^[]*?BindAddress\s*=\s*127\.0\.0\.1:(\d+)"),
        ):
            match = re.search(pattern, text, re.S)
            if not match:
                continue
            endpoint = f"{scheme}://127.0.0.1:{match.group(1)}"
            probe = _probe(endpoint)
            if not probe:
                continue
            rows.append(
                {
                    "id": f"warp-{index}-{scheme}",
                    "scheme": scheme,
                    "host": "127.0.0.1",
                    "port": int(match.group(1)),
                    "label": "cloudflare-warp",
                    "source": "warp_pool",
                    "trusted": True,
                    "exit_ip": probe["exit_ip"],
                }
            )
    if not rows:
        _say("nothing reachable; is `start` running?")
        return 2
    pool: dict[str, Any] = {"version": 1, "endpoints": []}
    if POOL_FILE.exists():
        try:
            pool = json.loads(POOL_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pool = {"version": 1, "endpoints": []}
    kept = [r for r in pool.get("endpoints") or [] if not str(r.get("id", "")).startswith("warp-")]
    pool["endpoints"] = rows + kept
    pool["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
    POOL_FILE.write_text(json.dumps(pool, indent=2), encoding="utf-8")
    distinct = len({r["exit_ip"] for r in rows})
    _say(f"merged {len(rows)} WARP endpoint(s), {distinct} distinct exit IP(s) -> {POOL_FILE.relative_to(ROOT)}")
    if distinct < len(rows):
        _say("note: profiles share an exit IP (normal for WARP in one region) — the per-IP cap is shared too")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Free Cloudflare WARP proxy pool")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="download wgcf + wireproxy")
    register = sub.add_parser("register", help="create N profiles and wireproxy configs")
    register.add_argument("--count", type=int, default=3)
    register.add_argument("--base-port", type=int, default=25344)
    sub.add_parser("start", help="launch wireproxy per profile")
    sub.add_parser("stop", help="kill recorded wireproxy processes")
    sub.add_parser("status", help="probe endpoints and show exit IPs")
    sub.add_parser("sync", help="merge live endpoints into .recon/proxies.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    os.makedirs(WARP_DIR, exist_ok=True)
    handlers = {
        "install": cmd_install,
        "register": cmd_register,
        "start": cmd_start,
        "stop": cmd_stop,
        "status": cmd_status,
        "sync": cmd_sync,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
