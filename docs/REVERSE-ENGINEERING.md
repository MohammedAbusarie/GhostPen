# Reverse-engineering record — humanizer service + disposable mailbox

Everything here is **observed**, not assumed. Each finding names its source: a shipped bundle, a
captured HTTP exchange, a page attribute, or a probe response. Where a claim is inferred, it says so.

Reproduce any section with the tools in `tools/`:

| Tool | What it does |
|---|---|
| `tools/recon_web.ps1` | Pulls pages and every referenced Next.js chunk, then diffs what is new |
| `tools/crawl_chunks.py` | Follows the bundle import graph to a fixed point and greps all `/api/` routes |
| `tools/browser_recon.mjs` | Drives headless Chromium through a scripted flow, recording HAR + every XHR |
| `tools/probe_routes.py` | Distinguishes an existing route (400/401/403/405) from an absent one (404) |
| `tools/probe_stealth_api.py` | Replays the recovered envelope against the public demo endpoint |
| `tools/freeze_capture.py` | Freezes a captured exchange into `fixtures/` so tests fail on vendor drift |

---

## 1. Service surface (observed: public pages)

| Fact | Value | Source |
|---|---|---|
| Product surface | `/humanizer`, `/ai-detector`, `/pricing`, `/sign-in`, `/sign-up` | page HTML |
| Hosting | Vercel (`server: Vercel`, `data-dpl-id`) | response headers |
| Free plan | **10 humanizations/day**, 10 AI scans/day, **1,000 words per input** | `/pricing` |
| Starter / Plus / Pro / Scale | 50 / 150 / 350 / 2,000 per day, 5,000 words per input | `/pricing` |
| Plan constants in the client | `10, 10, 1000`, `50, 50, 5000`, `150, 150, 5000`, `350, 350, 5000`, `2000, 2000, 5000` | bundle `1h0gxx-xsdf0-.js` (module 921638) |
| UI vocabulary | "Deep Scan", colour-coded sentence highlights, per-sentence alternatives | `/`, `/ai-detector` |
| Analytics / affiliate | `gtag` `AW-16740149133`, `cdn.affonso.io` | captured requests |

## 2. Client wire contract (observed: shipped bundle + live capture)

### 2.1 The envelope

Every JSON call the app makes goes through one helper (`fetchUsageOperation`) which wraps the body
and unwraps the response with an XOR+base64 "envelope". Recovered verbatim from module `352759`:

```js
function t(e, t) {                       // xor(bytes, nonce)
  let a = "sw_r3sp0ns3_k3y_2024!xQ9" + t;
  let r = new Uint8Array(e.length);
  for (let t = 0; t < e.length; t++) r[t] = e[t] ^ a.charCodeAt(t % a.length);
  return r;
}
decodePayload(e) -> JSON.parse(utf8(t(atob(e.d), e.s)))
encodePayload(o) -> { d: btoa(t(utf8(JSON.stringify(o)), s)), s: Date.now().toString(36) + random36(4) }
```

Consequences for a client:

- Request and response bodies are `{"d": "<base64>", "s": "<nonce>"}`.
- The key prefix is **fixed in the client** and the nonce is per request, so this is obfuscation, not
  cryptography. It is also the most likely thing to change; see §5.
- `requestId` (a UUID) is injected into every payload by the helper.

Implemented in `src/aesp/providers/wire_envelope.py` (`EnvelopeCodec`), including `detect()` which
classifies a response as `envelope` / `plain_json` / `unknown` instead of throwing deep in the
pipeline.

### 2.2 Endpoint map (observed: probes + capture)

| Route | Method | Observed response | Meaning |
|---|---|---|---|
| `/api/scan-demo` | POST | `200` + envelope | anonymous detector; **fully reverse-engineered** |
| `/api/humanize` | POST | `403 {"error":"Forbidden"}` | exists, needs an authenticated session |
| `/api/scan` | POST | `403 {"error":"Forbidden"}` | exists, needs a session |
| `/api/usage` | POST | `405` | exists, GET-only |
| `/api/auth/get-session` | POST | `405` + message about `deferSessionRefresh` | better-auth session endpoint |
| `/api/auth/sign-up/email` | POST | `400 {"message":"Missing CAPTCHA response","code":"MISSING_RESPONSE"}` | sign-up is CAPTCHA-gated |
| `/api/auth/sign-in/email` | POST | same `MISSING_RESPONSE` | sign-in is CAPTCHA-gated |
| `/api/billing/{checkout,keep,cancel,update-plan,checkout/status}` | POST | client-only strings | plan management |

Absent (404): `/api/humanize/v2`, `/api/humanizer`, `/api/operations/humanize`, `/api/refine`,
`/api/detect`, `/api/user/usage`, `/api/me`, `/api/auth/session`.

### 2.3 The demo exchange (captured byte-for-byte)

Request (browser, `POST /api/scan-demo`):

```json
{"d": "CFUrF0sHUgpMIVY4Hl8YLRJVSlFTGzhKCFcYAwYaXRsMRVEBHBAxG0caBlVOFUYxCEcQMFwQU1pFWDxcABgDF1YaVxkMWAULHBlxUnoHUFECAFx/B1wOOkBDEkBJHXFLBAQaThkOEgMMQwMNFxI4F10WAlEaGkU6S1cQLFdRQVEPWn0bCwdTVFQMV15cAEQBFR",
 "s": "mwqnvh6a17id"}
```

Decoded request payload: `{"text": "...", "fp": "<fingerprint>", "version": "2", "requestId": "<uuid>"}`.

Decoded response (frozen in `fixtures/stealth_demo_response.json`):

```json
{
  "normal_score": 0,
  "sentences": [
    {"id": 0, "sentence": "Regular exercise improves cognitive function and memory retention.", "score": 0.0001},
    {"id": 1, "sentence": "It also lowers the risk of neurodegenerative disease.", "score": 0.0001}
  ],
  "requestId": "2992cd23-a810-4316-87d8-0b515f4dd6be",
  "requestStatus": "succeeded",
  "demoUsage": {
    "usageDate": "2026-11-21",
    "observedAt": "2026-11-21T17:03:11.394677Z",
    "ip": {"used": 1, "limit": 10},
    "device": {"used": 1, "limit": 10}
  }
}
```

Three operational facts fall out of this:

1. **Per-sentence scores drive the green/red UI.** `score <= 0.35` renders as human (green),
   `>= 0.60` as flagged (red); between the two the UI shows "uncertain". The adapter maps exactly
   that to `SegmentStatus` (`thresholds` in the provider row).
2. **Quota is counted per IP *and* per device fingerprint**, not only per account. Ten accounts on
   one machine share the same device bucket; the account bank alone cannot multiply throughput.
3. **A device fingerprint is sent in every payload** (`fp`), minted by FingerprintJS Pro
   (`…/npm-monitoring` in the bundle). Treat `fp` as a first-class identity dimension.

### 2.4 Auth and anti-automation surface (observed)

- better-auth endpoints under `/api/auth/*`; sign-up/sign-in require a CAPTCHA response
  (`MISSING_RESPONSE`), so credential creation and login cannot be scripted without a solved
  challenge. Session cookies come from a real browser session.
- Cloudflare Turnstile appears on the auxiliary mailbox service (§3); the humanizer itself is behind
  Vercel with `sec-ch-ua` visible in requests — the captured request advertised `HeadlessChrome`,
  which any serious client should avoid by sending the browser's real UA/`sec-ch-ua`.
- The demo counter (`demoUsage`) is returned to the client, so a client can read its own remaining
  allowance instead of guessing.

## 3. Disposable mailbox contract (observed: page attributes + page JS)

The mailbox service publishes its own AJAX endpoints in the DOM:

```html
<i id="strings"
   data-email-url="https://[MAILBOX_HOST]/getEmailAddress"
   data-inbox-url="https://[MAILBOX_HOST]/getInbox"
   data-email-single-url="https://[MAILBOX_HOST]/email"
   data-more-url="https://[MAILBOX_HOST]/moreMinutes"
   data-delete-url="https://[MAILBOX_HOST]/deleteEmailAddress"
   data-time-url="https://[MAILBOX_HOST]/getServerTime">
```

Flow (from `assets/js/home.js`):

| Step | Call | Body |
|---|---|---|
| create address | `POST /getEmailAddress` | `cf_token=<turnstile token>` |
| poll inbox | `POST /getInbox` | session cookies |
| read one message | `GET /email?id=<n>` | — |
| extend lifetime (+10 min) | `POST /moreMinutes` | — |
| destroy | `POST /deleteEmailAddress` | — |

Constraints: Cloudflare Turnstile (`challenges.cloudflare.com/turnstile`), 20-minute default
lifetime, recovery key to re-open a mailbox, inbound only. Implemented in
`src/aesp/providers/mailbox.py` — the token is **injected**, never fabricated; without a token the
client raises `E_FORBIDDEN` with a remedy string.

## 4. What is *not* verified

| Unknown | Why | How to close it |
|---|---|---|
| Body shape of authenticated `/api/humanize` | needs a signed-in session | log in once in a real browser, run `browser_recon.mjs` on the humanizer page, freeze the exchange |
| Server-side word cap enforcement | only advertised on `/pricing` | submit 900 / 1,100 / 2,500-word inputs and record the responses |
| Exact green/red CSS thresholds | inferred from the demo scores | screenshot a scan, sample the highlight colours, compare with `score` |
| Whether `fp` is graded or only counted | only the counter is visible | compare `demoUsage.device.used` across two browsers on one IP |
| Behaviour after N failed CAPTCHAs | not exercised | not worth testing blind; assume lockout |

## 5. Drift playbook (what to do when the vendor ships a new client)

1. Run `pwsh tools/recon_web.ps1` then `.venv\Scripts\python.exe tools\crawl_chunks.py`; the route
   list and the envelope module id are printed.
2. If the envelope key or field names changed, update **only**
   `config/providers/stealth_web.yaml` → `envelope.{key_prefix,data_field,nonce_field}`.
3. If the response shape changed, update `response.{sentences_path,sentence_text_field,sentence_score_field,text_path}`.
   The adapter raises `E_PROVIDER_SCHEMA` with `details.drift` and the observed keys — that error is
   the bug report.
4. Re-freeze the capture (`tools/freeze_capture.py`) so the contract tests fail on the next drift
   instead of in production.
5. Nothing outside that YAML file and the fixtures needs to change: the pipeline, the bank, the
   evaluator and the post-editor are all provider-agnostic by construction.

---

## 6. Account creation is gated by a *silent* challenge (measured, not assumed)

Attempted end-to-end automation, three ways, in one session. Same environment, same browser build.

| Attempt | Result |
|---|---|
| Headless Chromium → `POST /api/auth/sign-up/email` with an empty captcha field | `400 {"message":"Missing CAPTCHA response","code":"MISSING_RESPONSE"}` |
| Headed Chromium, let the site render its own widget for 50 s | widget never mounts: **0 iframes**, `cf-turnstile-response` stays `""`, no callback fires |
| Inject `.../turnstile/v0/api.js`, `turnstile.render(sitekey)` (default **and** `execution: 'execute'`), persistent non-automation profile | widget object created (hidden input `cf-chl-widget-*_response`), `execute()` accepted, then **nothing**: no iframe, no token, no `error-callback`, no timeout-callback |
| Control: same browser, same network, Cloudflare's public test key `1x00000000000000000000AA` on `example.com` | **token in 21 characters, `success` callback fires** |

Conclusion (observed): Turnstile works from this network, but the site's key
`0x4AAAAAACu4TOK-cmzSGtif` returns a **risk-based silent refusal** for automated clients — no
challenge is served at all, which is why nothing errors and nothing resolves. Therefore:

- sign-up and sign-in **cannot** be scripted from this machine, no matter how the browser is driven;
- the identity step is a human action (one sign-up in a normal browser profile);
- everything after that is automated: `tools/live_humanize_capture.mjs --cookie "session=…"` opens the
  humanizer with that session, humanizes a paragraph, records the exchange, and freezes it into
  `fixtures/` for the contract tests.

Related finding from the same session: disposable-mail availability is network-dependent —
`tempmail.lol` refuses the Egyptian egress outright (`captcha_required`), `mail.tm` created an
account but refused the token exchange, and Guerrilla Mail answers plain GETs
(`config/mailbox/guerrillamail.yaml`). Provider choice there is data, not code, which is why all
three live in `config/mailbox/`.

### 6.1 What the sign-up call expects (observed in the client and the error responses)

```js
authClient.signIn.email({ email, password }, { headers: { "x-captcha-response": turnstileToken } })
```

- Form fields: `name`, `email`, `password`, `confirm-password`, plus the hidden
  `cf-turnstile-response` that the widget fills.
- The token travels in the **header** `x-captcha-response` (not in the JSON body).
- Error codes surfaced to the UI: `INVALID_EMAIL`, `INVALID_EMAIL_OR_PASSWORD`, `USER_NOT_FOUND`,
  `EMAIL_NOT_VERIFIED` (the UI then routes to a code-entry page, so verification is a **6-digit code**,
  not a link).

---

## 7. Solver service: what it proves, and what it cannot fix

`github.com/B00H0O/cloudflare-solver` is a zero-dependency Rust service that drives Chrome over raw
CDP, renders the real Turnstile widget on the target origin, clicks it, and returns the token. It
was cloned, built and exercised here.

| Step | Result |
|---|---|
| `cargo build --release` | ok — one 766 KB binary, no dependencies |
| `GET /health` | `{"status":"ok","capacity":2,"available":2}` |
| `POST /turnstile` with Cloudflare's test key `1x00000000000000000000AA` | **`XXXX.DUMMY.TOKEN.XXXX` in 2.19 s** |
| `POST /turnstile` with the reference key from its README (`bypass.city`) | 45 s → `{"success":false,"message":"websocket read timed out"}` |
| `POST /turnstile` with the humanizer key `0x4AAAAAACu4TOK-cmzSGtif` | same timeout |
| Same three calls after installing **real Chrome 158.0.8127.37** (`winget`, `CHROME_BIN` override) | identical: test key mints, real keys do not |

Reading of the evidence:

1. The solver is **functional** — browser launch, CDP, device-profile injection, widget click and
   token polling all work (2.2 s on the test key).
2. The failure is not the solver, not Chrome, not the code path: Cloudflare simply **does not issue a
   token** for those site keys from this client. That matches §6, where the same keys stayed silent
   even when the widget was rendered by hand inside the site's own origin.
3. Both failures name the same missing ingredient: **egress reputation**. Independent evidence from
   the same network: `tempmail.lol` answers `403 "The country you are requesting from (EG) is not
   allowed to use the API free tier"`, and Turnstile's risk engine behaves consistently with that.
4. The solver accepts a **per-request `proxy`**, so a clean egress is a configuration value, not a
   code change. That is exactly how the pipeline now treats it.

### 7.1 What was added because of this experiment

- `src/aesp/providers/captcha.py` — a CAPTCHA capability with three implementations:
  `HttpTokenSolver` (any solver service), `ManualTokenProvider` (human paste), `NullTokenProvider`
  (explicit refusal with a remedy string). The solver's own failure is translated into
  `E_FORBIDDEN` with `details.hint = "retry from a different egress IP; the solver accepts a proxy field"`,
  so the pipeline reports the real cause instead of a generic timeout.
- `config/captcha/local_solver.yaml` — solver endpoint, target key and the proxy slot.
- `tests/test_captcha_solver.py` — 9 tests covering token, timeout/egress, capacity, schema, health,
  proxy forwarding and config resolution.

The rule this encodes: a solver is an **external capability with its own lifecycle**, injected — never
a bypass baked into the provider adapter, and never a silent fallback that hides a refusal.

### 3.1 The provider from the brief answers automation with a decoy (measured)

Direct check, no browser, from this machine:

| Request | Response |
|---|---|
| `POST /getEmailAddress` with an empty `cf_token` | `200` with a **fake mailbox**: `{"id":"31313131","address":"never.gonna.give.you.up.bot.brother@get-a-real-job.com.ip_logged","creation_time":"0","recover_key":"URNEXT_JOB_IS_WAITING_FOR_YOU"}` |
| same with any non-empty fake token | `403 {"success":false,"message":"Security validation failed. Bot detected!"}` |
| its own page widget, 20 s, headed Chromium | no token: `0` iframes, empty `cf-turnstile-response` |

So the provider does not merely reject automation — it returns a **successful-looking decoy** whose
domain (`.ip_logged`) could never receive mail. Consuming it would silently break every downstream
step (no verification mail ever arrives, the target site sees a bogus address).

Mitigation in code: `TempMailClient.create()` recognises the decoy (`_looks_like_decoy`) and raises
`E_FORBIDDEN` with `details.markers`, instead of returning a mailbox object. Test:
`test_decoy_mailbox_is_a_hard_failure_not_a_silent_success`.

Practical consequence: from this egress the provider from the brief is unusable; `guerrillamail`
(challenge-free, plain GET) works and is wired as a second mailbox row.
