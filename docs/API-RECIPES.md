# Reverse-engineered HTTP API (from a recorded session)

Everything below was read off a real logged-in session: **7 exchanges** (`POST /api/humanize` ×5,
`POST /api/scan` ×2), recorded by `tools/live_record.mjs` and decoded with the site's own envelope.

Runnable client: `tools/sw_api.py` · batch runner: `tools/run_report.py` · raw capture:
`.recon/browser/live/record-*.jsonl` (git-ignored).

---

## 1. Auth

| Item | Value |
|---|---|
| Cookie | `__Secure-better-auth.session_token=<token>.<signature>` (URL-encoded signature) |
| Where it comes from | better-auth sign-in; the bare token alone does **not** authenticate (verified: returns `null`) |
| Session lifetime | 7 days (`expiresAt`), bound to user agent + IP |
| Header used | plain `Cookie:` — no bearer token, no CSRF header on these routes |

```powershell
$env:SW_COOKIE="__Secure-better-auth.session_token=…"
```

## 2. Envelope (both directions)

```js
const KEY = "sw_r3sp0ns3_k3y_2024!xQ9";
encode(obj) => { s: Date.now().toString(36) + rand36(4),
                 d: b64( xor(utf8(JSON.stringify(obj)), KEY + s) ) }
decode({d,s}) => JSON.parse( utf8( xor( b64decode(d), KEY + s ) ) )
```

```python
from aesp.providers.wire_envelope import EnvelopeCodec
codec = EnvelopeCodec()          # same key, same nonce shape
body = codec.encode({"text": "…", "fp": fp, "requestId": rid})   # → {"d": "...", "s": "..."}
data = codec.decode(response_json)                               # → dict
```

Both fields are mandatory; a rotated key or field name is reported by `codec.detect(...)` as
`schema: unknown` instead of throwing inside the pipeline.

## 3. Endpoints

### 3.1 `POST /api/humanize`

Request (decoded):

```json
{
  "text": "Person re-identification (Re-ID) is the task of finding the same pedestrian …",
  "level": 8,
  "model": "ghost-5.2-mini",
  "num_alternatives": 3,
  "fp": "9255ad5537aba5c644e50c2fe771454e",
  "is_rehumanize": false,
  "requestId": "520b5d22-fb7d-443e-b6c8-51d2a2f901bb"
}
```

Response (decoded) — **no "humanized text" field, no per-sentence score**:

```json
{
  "sentences": [
    {
      "id": 0,
      "original": "Person re-identification (Re-ID) is the task of finding the",
      "alternatives": [
        {"sentence": "Person re-identification (Re-ID) is the task of finding the", "rank": 0.9975},
        {"sentence": "…", "rank": 0.9975},
        {"sentence": "…", "rank": 0.7395}
      ]
    }
  ],
  "requestId": "…",
  "requestStatus": "succeeded",
  "parentRequestId": "…",
  "usage": {"planName": "Free", "maxWords": 1000, "usageDate": "2026-11-21", "observedAt": "…",
            "humanize": {"used": 4, "limit": 10}, "scan": {"used": 2, "limit": 10}}
}
```

Notes that decide the design:

- The **composed output is your choice**: take `alternatives[i].sentence` per sentence. `rank` is a
  similarity/confidence for the alternative, *not* a human-ness score — two alternatives can share
  the same rank.
- Some sentences come back with `alternatives: []` (e.g. a trailing `"rest."`), so a composer must
  fall back to `original`.
- `is_rehumanize: true` re-runs an existing `parentRequestId`; both were answered with
  `requestStatus: "succeeded"`.
- Word cap is enforced server-side: `1000` on Free. Over it → `400 {"code":"WORD_LIMIT","maxWords":1000}`.

### 3.2 `POST /api/scan`  (the green/red signal)

```json
{"text": "…", "fp": "9255ad5537aba5c644e50c2fe771454e", "requestId": "…"}
```

```json
{"normal_score": 0,
 "sentences": [{"id": 0, "sentence": "Person re-identification …", "score": 0.0241}],
 "requestId": "…", "requestStatus": "succeeded", "usage": { … }}
```

- `score` ∈ [0,1] = likelihood the sentence reads as AI; this is what the UI paints green/red.
  Working thresholds used by Ghost Pen: `score ≤ 0.35 → passed`, `≥ 0.60 → flagged`, between → uncertain.
- `normal_score` is the document-level roll-up (0, 0.8, 1 observed).
- Same 1,000-word cap: long text must be **split into chunks** (the batch runner does it on sentence
  boundaries).

### 3.3 cURL shape

```bash
# 1) encode the body (the envelope is not optional)
BODY=$(python -c "import json,sys;sys.path.insert(0,'src');
from aesp.providers.wire_envelope import EnvelopeCodec;
print(json.dumps(EnvelopeCodec().encode({'text':'Hello world.','fp':'<32-hex>','requestId':'<uuid>'})))")

# 2) call
curl -s https://stealthwriter.ai/api/scan \
  -H "content-type: application/json" \
  -H "cookie: $SW_COOKIE" \
  -H "origin: https://stealthwriter.ai" \
  -H "referer: https://stealthwriter.ai/dashboard/humanizer" \
  --data "$BODY"
```

## 4. Measured limits (Free plan, same day)

| Counter | Limit | Observed after our runs |
|---|---|---|
| humanize | 10/day | 6 used |
| scan | 10/day | 2 used (before the batch) |
| words per request | 1,000 | enforced (400 on overflow, both endpoints) |
| models | `ghost-5.2-mini` available; `ghost-5.2-pro` disabled on Free; `legacy` selectable | — |
| level | 1–10 (UI); accepted as an integer | — |

## 5. Result of the first real run (`tools/run_report.py --level 8`)

24 passages / 1,704 words → 2 groups (872 + 832 words):

| group | sentences | flagged (≥0.60) | normal_score |
|---|---|---|---|
| 1 | 41 | 24 | 1.0 |
| 2 | 40 | 32 | 0.8 |

So at **level 8 / ghost-5.2-mini** the site's own detector still flags most sentences of this
technical text — the humanizer returns alternatives, not a guarantee. That is exactly why the
pipeline treats `scan` as the evaluator and reruns only flagged sentences at a different level,
model, or alternative index instead of accepting the first output.

Artifacts: `out/report_humanized_<ts>.json` and `.md` (per-sentence verdicts + composed text).

## 6. Open questions (not yet measured)

| Question | How to settle it |
|---|---|
| Do higher `level` values reduce `scan` scores? | run the same group at level 10 and 5, compare `normal_score` (each run costs 1 humanize + 1 scan) |
| Do non-zero alternative indices score better? | same text, `--choice 1` / `2`, compare |
| Is `rank` a stable ordering signal? | correlate `rank` with `score` across a batch |
| Does `fp` change quota attribution? | observe `usage.humanize.used` after changing `fp` |
