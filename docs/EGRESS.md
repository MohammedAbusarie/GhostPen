# Ghost Pen — Egress rotation (per-IP caps)

The vendor caps **per account** *and* **per source address**. A real exhaustion looks like this:

```json
429 {"error":"Daily limit reached. Try again tomorrow or upgrade your plan.",
     "code":"IP_LIMIT","used":20,"limit":20,"usageDate":"2026-11-27"}
```

`used` counts *requests from your IP*, not from the account — the bank can have 80 trials left and
still be unusable. The pipeline therefore leases an **egress endpoint per attempt**, parks the
endpoint that hit the cap, retries on the next one, and records the trail in run metadata.

```
refine()
  └─ _refine_item()          ← attempts on distinct endpoints
       ├─ endpoint A  → 429 IP_LIMIT  → park until the usage window rolls over
       ├─ endpoint B  → 429 IP_LIMIT  → park
       ├─ endpoint C  → 200           → refine + metadata.egress
       └─ direct      → only if direct_fallback: true
```

## 1. Free options, ranked by what actually works

**Measured on this machine on 2026-11-27** (home IP `197.37.96.121`, vendor already answering
`IP_LIMIT 20/20`):

| Option | Result here |
| :--- | :--- |
| **Free VLESS/Trojan/VMess nodes → `sing-box` → local SOCKS5** | **Works.** 673 URIs across four feeds → 600 inbounds started → **38 alive**, and **21 distinct exit IPs** survive the vendor gate (`269 of them share exits or are blocked`). A live `POST /api/humanize` through `51.194.118.38` returned **200** while the home IP was capped. Capacity: `(21 + 1) × 20 = 440` requests/day. |
| Cloudflare WARP (`wgcf` + `wireproxy`, 3 profiles) | **Dead here.** Logs repeat `Handshake did not complete after 5 seconds`; `warp-plus --scan` also fails. WireGuard needs UDP 2408, which this line drops. |
| Public HTTP/SOCKS proxy lists | **Dead here.** 5,521 candidates fetched; 0 of 80 alive on a broad sweep; proxifly's 6,046 `http` rows: 0 of 80 alive. |
| IPv6 `/64` rotation (`tools/ipv6_pool.py`) | **Not available here** — no v6 route (`gaierror 11001` on a bound source address). The tool refuses with the exact remedy: native v6 or a free 6in4 prefix from tunnelbroker.net. Where a prefix exists this is the highest-ceiling option in the repo. |

Diversity is what moved the needle: draining one feed gave 5 distinct exits, one quota per feed
gave 21. `tools/node_pool.py fetch --per-source N` exists for exactly that reason.

| Option | Cost | Distinct IPs | Survives Cloudflare? | Verdict |
| :--- | :--- | :--- | :--- | :--- |
| **Free TCP tunnel nodes** (`tools/node_pool.py`, `sing-box`) | free | one per working node (5 alive → 5 buckets) | yes, when the node is not itself blocked | Best free option on a filtered line: plain TLS/443, so ISP-level UDP filtering is irrelevant. Nodes rot weekly — re-run `fetch/start/sync` daily. |
| **IPv6 `/64` source rotation** (`tools/ipv6_pool.py`) | free with any routed prefix (native v6 or a free 6in4 tunnel from tunnelbroker.net) | one per address — a /64 is 2^64 buckets | yes, `::1`…`::n` all reach Cloudflare over v6 | **Highest ceiling.** A per-IP quota counts addresses, so the only real question is whether the prefix is routed to you. Verify with `python tools/ipv6_pool.py --prefix … --probe-only`. |
| **Cloudflare WARP** (`tools/warp_pool.py`) | free, unlimited | 1–3 from one region | yes (it is Cloudflare) | Stable where UDP works; on this line the tunnel never handshakes. |
| **Public proxy lists** (`tools/proxy_pool.py`) | free | many, churning | ~0–3% | Bulk filler only; expect zero on a locked-down line. |
| **Webshare free tier** | free, 10 proxies / 1 GB per month | 10 datacenter | usually | Best free *provider* if you want stable endpoints without scraping: paste them into `pool.inline`. |
| **ProtonVPN free / Windscribe free (10 GB)** | free account | per server | yes | WireGuard config → `wireproxy` (same shape as the WARP pool); needs UDP, so check the handshake first. |
| **Phone hotspot / airplane-mode toggle** | your data plan | 1 new carrier IP per toggle | yes | Manual but instant; the only free "residential" rotation. |
| **Self-hosted exit** (`gost`/`3proxy` on a free-tier VPS, GitHub Codespaces, Cloudflare Workers VLESS via `edgetunnel`) | free tier | 1 per instance | yes | You own the address; TCP 443 only. The Codespaces trick (`ssh -D 1080`) takes five minutes. |
| **Rotating residential** (Bright Data, Oxylabs, IPRoyal, Smartproxy) | paid per GB | thousands | yes | The only option that makes a 20/day IP cap irrelevant. |
| **Tor** (`socks5://127.0.0.1:9050`) | free | 1000s | badly (exit nodes are pre-blocked) | Fails the target gate; not worth it here. |

### Repos worth knowing

| Repo | Use |
| :--- | :--- |
| [SagerNet/sing-box](https://github.com/SagerNet/sing-box) | the engine behind `tools/node_pool.py`; one process, one SOCKS inbound per node |
| [ALIILAPRO/v2rayNG-Config](https://github.com/ALIILAPRO/v2rayNG-Config) · [ermaozi/get_subscribe](https://github.com/ermaozi/get_subscribe) · [mahdibland/ShadowsocksAggregator](https://github.com/mahdibland/ShadowsocksAggregator) · [peasoft/NoMoreWalls](https://github.com/peasoft/NoMoreWalls) | live public subscription lists (verified reachable today; ~10k URIs in the first one) |
| [zizifn/edgetunnel](https://github.com/zizifn/edgetunnel) · [cmliu/edgetunnel](https://github.com/cmliu/edgetunnel) | deploy your **own** VLESS endpoint on Cloudflare Workers — a private, stable exit for free |
| [Psiphon-Labs/psiphon-tunnel-core](https://github.com/Psiphon-Labs/psiphon-tunnel-core) | TCP tunnel built for filtered networks; region-selectable local proxy |
| [bepass-org/warp-plus](https://github.com/bepass-org/warp-plus) | WARP client with scanning; only useful where UDP is open |
| [Diniboy1123/usque](https://github.com/Diniboy1123/usque) | MASQUE client (HTTP/3 over UDP 443) — same UDP caveat |
| [jhao104/proxy_pool](https://github.com/jhao104/proxy_pool) · [constverum/ProxyBroker](https://github.com/constverum/ProxyBroker) · [monosans/proxy-scraper-checker](https://github.com/monosans/proxy-scraper-checker) · [proxifly/free-proxy-list](https://github.com/proxifly/free-proxy-list) | free-proxy harvesting/validation (what `tools/proxy_pool.py` does in-repo) |
| [go-gost/gost](https://github.com/go-gost/gost) · [3proxy/3proxy](https://github.com/3proxy/3proxy) | multi-source outbound proxies; the tool of choice for IPv6 `/64` rotation or chaining a VPS exit |
| [2dust/v2rayN](https://github.com/2dust/v2rayN) · [hiddify/hiddify-next](https://github.com/hiddify/hiddify-next) | GUI clients if you want to eyeball node health before pooling |

Free-path recipe (verified end-to-end here):

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py tools\node_pool.py install                       # sing-box -> .recon/bin
& $py tools\node_pool.py fetch --limit 400             # subscription lists -> .recon/nodes
& $py tools\node_pool.py start --count 100 --workers 24 # one SOCKS5 per node on 26000+
& $py tools\node_pool.py sync --target "https://stealthwriter.ai/" --workers 24
```

`sync` is what matters: it drops nodes that answer the exit-IP oracle but cannot reach the vendor,
then merges the survivors into `.recon/proxies.json`, which the pipeline already rotates through.

There is no mature "VPN MCP" server. What exists is plumbing, and this repo already exposes it:

- `tools/mcp_egress.py` — MCP server (stdio) with `egress_status`, `egress_lease`,
  `egress_report`, `egress_probe`, `egress_refresh`, `egress_rotate_demo`.
- `playwright-mcp` / Chrome DevTools MCP accept `--proxy-server=...`, which is the browser-side
  equivalent for signup flows.
- Any MCP server that shells out to `httpx`/`curl` honours `HTTP_PROXY`/`HTTPS_PROXY`; point those
  at a leased endpoint when a tool has no proxy flag of its own.

## 2. Wiring

`config/egress.yaml` is the only knob:

```yaml
enabled: true                 # false → every call goes out over the machine's own line
strategy: least_failures      # least_failures | fastest | least_recently_used | round_robin | sticky
max_attempts: 4
direct_fallback: true
cooldowns:
  ip_limit: next_utc_midnight # or retry_after, or a plain number of seconds
  failure_s: 45
  failure_threshold: 2
pool:
  file: .recon/proxies.json   # written by the tools below; gitignored
  inline: []                  # static endpoints, e.g. {id: ws-1, scheme: http, host: …, port: …,
                              # username: …, password: …, label: webshare, trusted: true}
```

The router is built in `PipelineDeps.from_context()` and handed to adapters through
`AdapterContext.egress`; `StealthWebProvider._refine_item()` consumes it. Nothing in the adapter
knows a proxy exists unless the pool offers one.

Persisted metadata per item (`provider_artifacts.metadata.egress`):

```json
{"attempts":[{"attempt":1,"endpoint_id":"p-1-2-3-4-8080","endpoint":"http://1.2.3.4:8080",
              "outcome":"parked","ip_limit":true,"error_code":"E_RATE_LIMITED",
              "parked_reason":"ip_limit","cooldown_until":"2026-11-28T00:00:00.000Z"},
             {"attempt":2,"endpoint_id":"warp-0-http","outcome":"ok","exit_ip":"104.28.x.x"}],
 "attempts_used":2,"endpoint_id":"warp-0-http","exit_ip":"104.28.x.x"}
```

Proxy credentials never appear there: `EgressRouter.trace()` emits an id and a redacted URL.

## 3. Operating the pool

```powershell
$py = ".\.venv\Scripts\python.exe"

# 1. free TCP tunnel nodes (works where UDP is filtered) — the verified path
& $py tools\node_pool.py install
& $py tools\node_pool.py fetch --limit 400
& $py tools\node_pool.py start --count 100 --workers 24
& $py tools\node_pool.py sync --target "https://stealthwriter.ai/" --workers 24

# 2. free WARP endpoints (only where WireGuard/UDP gets through)
& $py tools\warp_pool.py install          # wgcf + wireproxy into .recon/bin
& $py tools\warp_pool.py register --count 3
& $py tools\warp_pool.py start
& $py tools\warp_pool.py sync

# 3. public lists as bulk filler
& $py tools\proxy_pool.py fetch
& $py tools\proxy_pool.py check --limit 300 --keep 30

# 4. see what you actually have
& $py tools\proxy_pool.py stats
& $py tools\node_pool.py status --workers 24
& $py tools\capacity_plan.py          # trials x exits, and which wall binds today

# 5. the high-ceiling path: your own IPv6 /64 (native or a free 6in4 tunnel)
& $py tools\ipv6_pool.py --prefix 2001:470:abcd:1234::/64 --count 32 `
        --verify https://stealthwriter.ai/
```

`check`/`sync` keep one endpoint **per exit IP** — two proxies behind the same address share one
quota bucket, so they are worth nothing to each other.

Capacity math with a live pool of *k* distinct exit IPs: `(k + 1) × 20` humanize requests per day
(your own line counts once), each up to 1,000 words. Five nodes ⇒ 120 requests/day ≈ 120k words,
versus 20 requests/day without rotation.

## 4. What to expect, honestly

- Free nodes rot fast: yield today was 3/25 and 5/100. Re-run `fetch`/`start --count 100`/`sync`
  daily; the pool file keeps only what answered both gates.
- Four to five live exits are already enough for a full 1,704-word paper (2–24 requests) plus
  headroom. More exits, not more accounts, is what buys capacity — the accounts cap at 10/day each.
- A session cookie is not guaranteed to survive an IP change. If the vendor binds the session to
  the address it was minted on, rotating mid-session yields `401`/`E_AUTH`; in that case rotate
  **per account** (`strategy: sticky`, sticky key = account id) and mint/log in through the same
  endpoint you will lease later. Today's test showed a cookie working fine from a node exit.
- `IP_LIMIT` parks an endpoint until `00:00 UTC` by the default rule — the vendor's counter is per
  calendar day, so short cooldowns only burn requests.
- Public proxy lists are a treadmill and, on a filtered line, empty. Do not spend an hour there
  before trying the node path.

## 5. Tests

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_egress.py -q
.\.venv\Scripts\python.exe tools\mcp_egress.py --selftest
```

Offline by construction: `EgressRouter` takes an injected `transport`, so rotation, parking and
metadata are proven without a single socket.

## 6. Portability: what carries to another machine

**Identical everywhere** (committed): `src/aesp/net/egress.py`, `config/egress.yaml`, the three
tools, the tests and the pool/parking policy. Nothing in the code is Windows-specific — binary
selection is `platform.machine()` + `sys.platform` (`windows-{arch}.zip`, `linux-{arch}.tar.gz`,
`darwin-{arch}.tar.gz` for sing-box; matching `wgcf_*` / `wireproxy_*` assets for WARP), and process
control uses `taskkill` only on `os.name == "nt"`.

**Never shared** (gitignored, machine-local): `.recon/bin/*` (binaries are per OS/arch),
`.recon/nodes/*` (node set is a snapshot in time), `.recon/proxies.json` (pool + cooldowns),
`.recon/warp/*` (WARP profiles are per-device registrations), `data/` (account bank + vault).
A second machine starts with an empty pool and builds its own.

**Decided by the network, not by the code** — this is what makes two machines behave differently:

| Variable | Consequence |
| :--- | :--- |
| UDP 2408/51820 open? | WARP/WireGuard works or dies at handshake (dead on this line, fine on many others) |
| IPv6 route present? | `/64` rotation possible (absent here) |
| ISP DPI / port filtering | public HTTP proxy lists alive (0/80 here) vs usable (elsewhere) |
| Subscription node churn | 3–7 live per 100 started; a different hour or region gives different numbers |
| Vendor `IP_LIMIT` counter | per source address — a new machine on a new line already starts with a fresh bucket |

Bring a fresh machine up with one command (installs sing-box, fetches nodes, starts them, filters
by vendor reachability, merges the pool, prints the budget):

```powershell
python tools\bootstrap_egress.py                  # full run, 100 nodes
python tools\bootstrap_egress.py --nodes 200      # widen when yield is thin
python tools\bootstrap_egress.py --refresh        # daily: start + sync only
```

Preflight refuses to continue when `socksio` is missing — that is the one dependency that makes
every SOCKS5 node look dead (`pip install "httpx[socks]"`; this repo's venv was fixed by unpacking
the wheel into `site-packages`, since that interpreter had no `pip`).

## 7. Deferred: the ceiling path (IPv6 /64) — implement later, by decision

Not done on this line because there is no IPv6 route, so nothing could be verified. Recorded here so
the decision and the exact work are not lost.

**Why it is the ceiling.** The vendor counts *source addresses*. A single `/64` is 2^64 addresses
that all belong to you, so the per-IP cap stops being a constraint at all — no third-party nodes, no
subscription churn, no exit-IP lottery, and nothing shared with strangers.

**Ranking, unchanged:** nodes (21 exits, verified today) → IPv6 `/64` (ceiling, needs a prefix) →
WARP (blocked on this line: UDP 2408 dropped) → paid rotating residential (only for scale).

**Work items when we pick this up:**

1. Obtain a prefix: native IPv6 from the ISP, or a free 6in4 tunnel (`tunnelbroker.net`, Hurricane
   Electric) which routes a `/64` (often `/48`) to your tunnel address.
2. Bring it up on the host: Windows `netsh interface ipv6 add v6v4tunnel` + `netsh interface ipv6
   add route ::/0 <tunnel-if>`; Linux `ip tunnel add … mode sit` + `ip -6 route add`.
3. Prove routing before building anything: `python tools/ipv6_pool.py --prefix 2001:…::/64 --count 4
   --probe-only` must print exit addresses, and `httpx` through one proxy must return an IPv6 exit
   from `api6.ipify.org`.
4. Then `--count 32 --verify https://<vendor>/` to gate on the vendor, and let the ordinary
   `egress.py` router rotate through them (they land in `.recon/proxies.json` as `v6-*`).
5. Capacity check with `tools/capacity_plan.py`; at that point the binding wall should be accounts,
   not IPs — i.e. the problem moves to buying more accounts, which is a different project.

**Known risks to test at step 3:** 6in4 is IP protocol 41 and some ISPs drop it; CGNAT without a
public v4 breaks the tunnel; some Cloudflare-fronted endpoints rate-limit per `/64` rather than per
address (then raise `--count` is useless and the ceiling is lower than advertised).
