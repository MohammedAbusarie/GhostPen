/**
 * Account-bank recorder for a real Brave installation, attached over CDP.
 *
 * It does NOT launch a lookalike browser. It connects to the Brave instance you started with
 * --remote-debugging-port=9222, uses whichever tab is open, and snapshots the session each time you
 * log in with a different account.
 *
 * Usage:
 *   node tools/brave_bank_recorder.mjs [--cdp http://127.0.0.1:9222] [--minutes 45]
 */
import { chromium } from 'playwright';
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};

const OUT = resolve('.recon/accounts');
mkdirSync(OUT, { recursive: true });
const CDP = arg('cdp', 'http://127.0.0.1:9222');
const minutes = Number(arg('minutes', '45'));
const HOST = 'https://stealthwriter.ai';
const KEY = 'sw_r3sp0ns3_k3y_2024!xQ9';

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

const seen = new Map();
console.log(`[bank] connecting to Brave at ${CDP} …`);
const browser = await chromium.connectOverCDP(CDP);
const context = browser.contexts()[0] || (await browser.newContext());
const pages = context.pages();
const page = pages[0] || (await context.newPage());
console.log(`[bank] attached · ${pages.length} tab(s) · current url: ${page.url()}`);

// Make sure a usable tab exists (the user can navigate it freely afterwards).
if (!page.url().includes('stealthwriter.ai')) {
  await page.goto(`${HOST}/sign-in`, { waitUntil: 'domcontentloaded', timeout: 60000 }).catch(() => {});
}
console.log('[bank] log in with each account, wait ~4 s, sign out, next account. Close the tab when done.');

async function snapshot() {
  let cookies;
  try {
    cookies = await context.cookies(HOST);
  } catch {
    return null;
  }
  const sessionCookie = cookies.find((c) => c.name.includes('session_token') && c.value.length > 40);
  if (!sessionCookie) return null;

  const headers = {
    Accept: 'application/json',
    Referer: `${HOST}/dashboard/humanizer`,
    Origin: HOST,
    Cookie: `${sessionCookie.name}=${sessionCookie.value}`,
  };
  let session;
  try {
    session = await (await fetch(`${HOST}/api/auth/get-session`, { headers })).json();
  } catch {
    return null;
  }
  const email = session?.user?.email;
  if (!email) return null;

  let usage = null;
  try {
    usage = decodeEnvelope(await (await fetch(`${HOST}/api/usage`, { headers })).json());
  } catch {}

  const record = {
    email,
    user_id: session?.user?.id ?? null,
    name: session?.user?.name ?? null,
    cookie_name: sessionCookie.name,
    cookie_value: sessionCookie.value,
    expires_at: session?.session?.expiresAt ?? null,
    ip: session?.session?.ipAddress ?? null,
    user_agent: session?.session?.userAgent ?? null,
    plan: usage?.planName ?? null,
    max_words: usage?.maxWords ?? null,
    usage_date: usage?.usageDate ?? null,
    humanize_left: usage?.humanize ? usage.humanize.limit - usage.humanize.used : null,
    humanize_used: usage?.humanize?.used ?? null,
    scan_left: usage?.scan ? usage.scan.limit - usage.scan.used : null,
    scan_used: usage?.scan?.used ?? null,
    browser: 'brave-cdp',
    captured_at: new Date().toISOString(),
  };

  const previous = seen.get(email);
  if (previous && previous.cookie_value === record.cookie_value) return record;
  seen.set(email, record);
  const safe = email.replace(/[^a-z0-9._-]/gi, '_');
  writeFileSync(resolve(OUT, `${safe}.json`), JSON.stringify(record, null, 2));
  appendFileSync(resolve(OUT, 'bank-index.jsonl'), JSON.stringify({ email, captured_at: record.captured_at }) + '\n');
  console.log(
    `[bank] captured ${seen.size}: ${email} · plan=${record.plan} · humanize_left=${record.humanize_left} · scan_left=${record.scan_left}`,
  );
  return record;
}

let lastStatus = '';
let finished = false;
const timer = setInterval(async () => {
  if (finished) return;
  try {
    const record = await snapshot();
    const status = record ? `in:${record.email}` : 'out';
    if (status !== lastStatus) {
      console.log(`[bank] state → ${record ? record.email : 'signed out / no session'}`);
      lastStatus = status;
    }
  } catch (err) {
    console.error('[bank] poll error:', String(err).slice(0, 140));
  }
}, 2000);

browser.on('disconnected', () => finish('brave-closed'));
setTimeout(() => finish('timeout'), minutes * 60 * 1000);

function finish(why) {
  if (finished) return;
  finished = true;
  clearInterval(timer);
  const summary = {
    stoppedBy: why,
    at: new Date().toISOString(),
    accounts: [...seen.values()].map((a) => ({
      email: a.email,
      plan: a.plan,
      humanize_left: a.humanize_left,
      scan_left: a.scan_left,
      expires_at: a.expires_at,
    })),
  };
  writeFileSync(resolve(OUT, 'bank-summary.json'), JSON.stringify(summary, null, 2));
  console.log(`[bank] stopped (${why}); captured ${seen.size} account(s)`);
  for (const a of summary.accounts) {
    console.log(`[bank]   ${a.email}  plan=${a.plan}  humanize_left=${a.humanize_left}  scan_left=${a.scan_left}`);
  }
  process.exit(0);
}

await new Promise((res) => {
  const t = setInterval(() => {
    if (finished) {
      clearInterval(t);
      res();
    }
  }, 1000);
});
