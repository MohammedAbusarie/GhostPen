/**
 * Account-bank recorder: you log in/out with each account, it snapshots every session.
 *
 * A browser holds one session per site, so the recorder polls the cookie jar and the session
 * endpoint; whenever the identity changes (or a fresh login lands) it stores that account's
 * credential set, verifies it against /api/auth/get-session, reads its plan quota from
 * GET /api/usage (no quota spend), and appends it to the bank folder.
 *
 * Usage:
 *   node tools/account_bank_recorder.mjs [--minutes 40]
 *
 * You: open the window, log in with account 1, wait ~4 s, sign out, log in with account 2, …
 * Close the window when finished. Nothing is printed beyond masked ids and emails.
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
const minutes = Number(arg('minutes', '40'));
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

const seen = new Map(); // email -> record
const browser = await chromium.launch({
  headless: false,
  args: ['--disable-blink-features=AutomationControlled', '--start-maximized'],
});
const context = await browser.newContext({
  viewport: null,
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/158.0.0.0 Safari/537.36',
});
const page = await context.newPage();
await page.goto(`${HOST}/sign-in`, { waitUntil: 'domcontentloaded', timeout: 60000 }).catch(() => {});
console.log('[bank] window ready — log in with each account, pause ~4 s, then sign out.');
console.log(`[bank] watching cookie jar; saving to ${OUT}`);

let finished = false;
const finish = async (why) => {
  if (finished) return;
  finished = true;
  const summary = {
    stoppedBy: why,
    at: new Date().toISOString(),
    accounts: [...seen.values()].map((a) => ({
      email: a.email,
      user_id: a.user_id,
      captured_at: a.captured_at,
      expires_at: a.expires_at,
      plan: a.plan,
      humanize_left: a.humanize_left,
      scan_left: a.scan_left,
    })),
  };
  writeFileSync(resolve(OUT, 'bank-summary.json'), JSON.stringify(summary, null, 2));
  console.log(`[bank] stopped (${why}); captured ${seen.size} account(s)`);
  for (const a of summary.accounts) {
    console.log(`[bank]   ${a.email}  plan=${a.plan}  humanize_left=${a.humanize_left}  scan_left=${a.scan_left}`);
  }
  try {
    await context.close();
    await browser.close();
  } catch {}
};

async function snapshot() {
  const cookies = await context.cookies(HOST);
  const sessionCookie = cookies.find((c) => c.name.includes('session_token') && c.value.length > 40);
  if (!sessionCookie) return null;

  const cookieHeader = `${sessionCookie.name}=${sessionCookie.value}`;
  const headers = {
    'User-Agent':
      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
      'Chrome/158.0.0.0 Safari/537.36',
    Accept: 'application/json',
    Referer: `${HOST}/dashboard/humanizer`,
    Origin: HOST,
    Cookie: cookieHeader,
  };

  let session;
  try {
    const res = await fetch(`${HOST}/api/auth/get-session`, { headers });
    session = await res.json();
  } catch {
    return null;
  }
  const email = session?.user?.email;
  if (!email) return null;

  let usage = null;
  try {
    const res = await fetch(`${HOST}/api/usage`, { headers });
    usage = decodeEnvelope(await res.json());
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
    console.error('[bank] poll error:', String(err).slice(0, 160));
  }
}, 2000);

browser.on('disconnected', () => {
  clearInterval(timer);
  finish('browser-closed');
});
setTimeout(() => {
  clearInterval(timer);
  finish('timeout');
}, minutes * 60 * 1000);

await new Promise((res) => {
  const t = setInterval(() => {
    if (finished) {
      clearInterval(t);
      res();
    }
  }, 1000);
});
