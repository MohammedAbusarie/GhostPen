/**
 * Interactive recorder: you drive, it records.
 *
 * Opens a headed browser with your session, keeps it open, and writes every /api/ exchange
 * (full bodies, decoded envelope) to .recon/browser/live/record-<ts>.jsonl plus a summary JSON.
 * Close the browser window (or let --minutes elapse) to finish.
 *
 * Usage:
 *   node tools/live_record.mjs --cookie "<__Secure-better-auth.session_token=…>" [--minutes 30]
 */
import { chromium } from 'playwright';
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const stamp = new Date().toISOString().replace(/[:.]/g, '-');
const JSONL = resolve(OUT, `record-${stamp}.jsonl`);
const SUMMARY = resolve(OUT, `record-${stamp}.json`);
const cookie = (arg('cookie') || '').replace(/^['"]|['"]$/g, '');
const minutes = Number(arg('minutes', '30'));
const KEY = 'sw_r3sp0ns3_k3y_2024!xQ9';

/** Same envelope as the site's client: base64(xor(json, key + nonce)). */
function decodeEnvelope(payload) {
  try {
    if (!payload || typeof payload !== 'object' || !payload.d) return null;
    const nonce = String(payload.s || '');
    const raw = Buffer.from(payload.d, 'base64');
    const key = Buffer.from(KEY + nonce, 'utf8');
    const out = Buffer.alloc(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw[i] ^ key[i % key.length];
    return JSON.parse(out.toString('utf8'));
  } catch {
    return null;
  }
}

const exchanges = [];
const browser = await chromium.launch({
  headless: false,
  args: ['--disable-blink-features=AutomationControlled', '--start-maximized'],
});
const context = await browser.newContext({
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/158.0.0.0 Safari/537.36',
  viewport: null,
});
if (cookie && cookie.includes('=')) {
  const [name, ...rest] = cookie.split('=');
  await context.addCookies([
    { name: name.trim(), value: rest.join('='), domain: 'stealthwriter.ai', path: '/', secure: name.startsWith('__Secure-') },
  ]);
}

const page = await context.newPage();
page.on('response', async (res) => {
  if (!res.url().includes('/api/')) return;
  const req = res.request();
  let body = null;
  try {
    body = await res.text();
  } catch {}
  let decoded = null;
  try {
    decoded = decodeEnvelope(JSON.parse(body));
  } catch {}
  const record = {
    at: new Date().toISOString(),
    status: res.status(),
    method: req.method(),
    url: res.url(),
    requestBody: req.postData() ?? null,
    requestDecoded: (() => {
      try {
        return decodeEnvelope(JSON.parse(req.postData() || 'null'));
      } catch {
        return null;
      }
    })(),
    responseBytes: body?.length ?? 0,
    responseDecoded: decoded,
    responseRawHead: decoded ? null : (body || '').slice(0, 300),
  };
  exchanges.push(record);
  appendFileSync(JSONL, JSON.stringify(record) + '\n');
  const short = record.url.replace('https://stealthwriter.ai', '');
  const shape = decoded && typeof decoded === 'object' ? Object.keys(decoded).slice(0, 8).join(',') : 'not-envelope';
  console.log(`[rec] ${record.status} ${record.method} ${short} | res ${record.responseBytes}B | keys: ${shape}`);
});

await page.goto('https://stealthwriter.ai/dashboard/humanizer', { waitUntil: 'domcontentloaded', timeout: 60000 });
console.log(`[rec] ready — drive the page. Recording to ${JSONL} (auto-stop in ${minutes} min).`);

let finished = false;
const finish = async (why) => {
  if (finished) return;
  finished = true;
  try {
    await page.screenshot({ path: resolve(OUT, `record-${stamp}-final.png`) });
  } catch {}
  writeFileSync(SUMMARY, JSON.stringify({ stoppedBy: why, at: new Date().toISOString(), exchanges }, null, 2));
  console.log(`[rec] stopped (${why}); ${exchanges.length} exchanges → ${SUMMARY}`);
  try {
    await context.close();
    await browser.close();
  } catch {}
};

browser.on('disconnected', () => finish('browser-closed'));
context.on('close', () => finish('context-closed'));
setTimeout(() => finish('timeout'), minutes * 60 * 1000);

// Keep the process alive while the window is open.
await new Promise((res) => {
  const t = setInterval(() => {
    if (finished) {
      clearInterval(t);
      res();
    }
  }, 1000);
});
