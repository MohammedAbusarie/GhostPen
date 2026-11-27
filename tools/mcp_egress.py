"""Minimal MCP server (stdio, newline-delimited JSON) that exposes the egress pool to any agent.

No SDK dependency on purpose: this file speaks the three methods a client needs
(``initialize``, ``tools/list``, ``tools/call``) so it can be dropped into any MCP host config.

Register it (example for a generic MCP client config):

    {
      "mcpServers": {
        "egress": {
          "command": "F:\\\\AOS-Humanizer\\\\.venv\\\\Scripts\\\\python.exe",
          "args": ["F:\\\\AOS-Humanizer\\\\tools\\\\mcp_egress.py"]
        }
      }
    }

Tools:
    egress_status()                        pool snapshot: available / parked / exit IPs
    egress_lease(strategy?)                lease one endpoint → {"id", "url", "exit_ip"}
    egress_report(endpoint_id, outcome)    ok | failure | ip_limit (parks until the window resets)
    egress_probe(proxy)                    validate one proxy spec, return exit IP + latency
    egress_refresh(limit?, keep?)          run fetch + check, rewrite .recon/proxies.json
    egress_rotate_demo(count?)             prove N endpoints give N exit IPs

Every tool returns MCP content blocks; errors come back as ``isError`` text, never as a crash.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aesp.net import ProxyPool  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
POOL_FILE = ROOT / ".recon" / "proxies.json"
CONFIG_FILE = ROOT / "config" / "egress.yaml"

_state: dict[str, Any] = {"pool": None}


def _load_pool() -> ProxyPool:
    if _state["pool"] is None:
        import yaml

        doc = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
        cfg = dict(doc or {})
        cfg.setdefault("pool", {})
        cfg["pool"]["file"] = str(POOL_FILE)
        _state["pool"] = ProxyPool.from_config(cfg, root=ROOT)
    return _state["pool"]


def _tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "egress_status",
            "description": "Snapshot of the egress pool: total, available, parked, exit IPs.",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "egress_lease",
            "description": "Lease one proxy endpoint for the next outbound call.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "strategy": {
                        "type": "string",
                        "enum": ["least_failures", "fastest", "least_recently_used", "round_robin", "sticky"],
                    }
                },
            },
        },
        {
            "name": "egress_report",
            "description": "Report what happened on a leased endpoint so the pool can park or credit it.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "endpoint_id": {"type": "string"},
                    "outcome": {"type": "string", "enum": ["ok", "failure", "ip_limit"]},
                    "detail": {"type": "string"},
                },
                "required": ["endpoint_id", "outcome"],
            },
        },
        {
            "name": "egress_probe",
            "description": "Validate a single proxy spec (host:port or scheme://host:port).",
            "inputSchema": {
                "type": "object",
                "properties": {"proxy": {"type": "string"}},
                "required": ["proxy"],
            },
        },
        {
            "name": "egress_refresh",
            "description": "Harvest public sources and re-validate them into .recon/proxies.json.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "sample size to probe (default 300)"},
                    "keep": {"type": "integer", "description": "max endpoints to keep"},
                },
            },
        },
        {
            "name": "egress_rotate_demo",
            "description": "Probe N pooled endpoints and report how many distinct exit IPs they give.",
            "inputSchema": {"type": "object", "properties": {"count": {"type": "integer"}}},
        },
    ]


def _text(payload: Any, *, error: bool = False) -> dict[str, Any]:
    body = payload if isinstance(payload, str) else json.dumps(payload, indent=2, ensure_ascii=False)
    return {"content": [{"type": "text", "text": body}], "isError": error}


def _tool_status(_args: dict[str, Any]) -> dict[str, Any]:
    pool = _load_pool()
    stats = pool.stats()
    return _text(
        {
            "available": stats["available"],
            "parked": stats["parked"],
            "exit_ips": sorted({r["exit_ip"] for r in stats["endpoints"] if r.get("exit_ip")}),
            "endpoints": stats["endpoints"],
        }
    )


def _tool_lease(args: dict[str, Any]) -> dict[str, Any]:
    pool = _load_pool()
    if args.get("strategy"):
        pool.strategy = args["strategy"]
    endpoint = pool.lease()
    if endpoint is None:
        return _text("no endpoint available; run egress_refresh", error=True)
    return _text(
        {
            "id": endpoint.id,
            "url": endpoint.url,
            "scheme": endpoint.scheme,
            "exit_ip": endpoint.exit_ip,
            "cooldown_until": endpoint.cooldown_until,
        }
    )


def _tool_report(args: dict[str, Any]) -> dict[str, Any]:
    pool = _load_pool()
    endpoint = pool.get(str(args.get("endpoint_id")))
    if endpoint is None:
        return _text(f"unknown endpoint {args.get('endpoint_id')!r}", error=True)
    outcome = str(args.get("outcome", "ok"))
    if outcome == "ok":
        pool.mark_success(endpoint)
    elif outcome == "ip_limit":
        pool.mark_ip_limit(endpoint)
    else:
        pool.mark_failure(endpoint, error=str(args.get("detail") or "reported failure"))
    pool.save(POOL_FILE)
    return _text({"endpoint_id": endpoint.id, "parked_reason": endpoint.parked_reason,
                  "cooldown_until": endpoint.cooldown_until})


def _tool_probe(args: dict[str, Any]) -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "proxy_pool.py"), "probe", str(args["proxy"])],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return _text(result.stdout.strip() or result.stderr.strip(), error=result.returncode != 0)


def _tool_refresh(args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit") or 300)
    keep = int(args.get("keep") or 0)
    fetch = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "proxy_pool.py"), "fetch"],
        capture_output=True,
        text=True,
        timeout=600,
    )
    check = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "proxy_pool.py"), "check", "--limit", str(limit),
         "--keep", str(keep)],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    _state["pool"] = None
    ok = check.returncode == 0
    return _text(
        {"fetch": fetch.stdout.strip()[-400:], "check": check.stdout.strip()[-2000:] or check.stderr[-800:]},
        error=not ok,
    )


def _tool_rotate_demo(args: dict[str, Any]) -> dict[str, Any]:
    count = int(args.get("count") or 3)
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "proxy_pool.py"), "rotate-demo", "--count", str(count)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    return _text(result.stdout.strip() or result.stderr.strip(), error=result.returncode != 0)


HANDLERS = {
    "egress_status": _tool_status,
    "egress_lease": _tool_lease,
    "egress_report": _tool_report,
    "egress_probe": _tool_probe,
    "egress_refresh": _tool_refresh,
    "egress_rotate_demo": _tool_rotate_demo,
}


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ghostpen-egress", "version": "0.1.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _tools()}}
    if method == "tools/call":
        name = str(params.get("name"))
        handler = HANDLERS.get(name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": _text(f"unknown tool {name!r}", error=True),
            }
        try:
            return {"jsonrpc": "2.0", "id": msg_id, "result": handler(params.get("arguments") or {})}
        except Exception as exc:  # keep the server alive; report the failure as content
            return {"jsonrpc": "2.0", "id": msg_id, "result": _text(f"{type(exc).__name__}: {exc}", error=True)}
    if method in ("ping", "logging/setLevel"):
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def serve() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        response = handle(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def selftest() -> int:
    """Local, offline proof that the protocol surface answers."""
    lease = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert lease and lease["result"]["tools"]
    status = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "egress_status", "arguments": {}}})
    assert status and "content" in status["result"]
    print(json.dumps({"ok": True, "tools": len(lease["result"]["tools"]),
                      "status_preview": status["result"]["content"][0]["text"][:160]}))
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    raise SystemExit(serve())
