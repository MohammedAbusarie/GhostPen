/**
 * Verify one existing account: get a fresh code, enter it in the six-box OTP, capture the session.
 *
 * The verify screen is a six-box OTP (inputmode=numeric, auto-advance) — traced from the real page.
 * Codes are read from Outlook Classic over COM, optionally from a named store (an IMAP Gmail account
 * added to the same profile) and matched to the exact address, so nothing is guessed and no previous
 * account's code is reused.
 *
 * Usage:
 *   node tools/verify_account.mjs --email "newis.new55@gmail.com" [--password KASER12345]
 *        [--code 123456] [--resend] [--store new.is.new55@gmail.com] [--wait 180]
 *
 * Code source order: --code → .recon/verify_code.txt → Outlook (store/address aware) → IMAP.
 * Output: .recon/accounts/<email>.json (with cookie) and an entry in the ledger.
 */
import { chromium } from 'playwright';
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};
const flag = (name) => process.argv.includes(`--${name}`);

const email = arg('email');
if (!email) throw new Error('--email required');
const password = arg('password', 'KASER12345');
let code = arg('code');
const codeFile = resolve(ROOT, arg('code-file', '.recon/verify_code.txt'));
const waitSeconds = Number(arg('wait', '30'));
const store = arg('store', '');
const fromHint = arg('from-hint', 'stealthwriter');
const wantResend = flag('resend');

const OUT = resolve(ROOT, '.recon/accounts');
mkdirSync(OUT, { recursive: true });
const LEDGER = resolve(OUT, 'ledger.json');
const safe = email.replace(/[^a-z0-9._-]/gi, '_');

function readLedger() {
  try {
    return JSON.parse(readFileSync(LEDGER, 'utf8'));
  } catch {
    return { accounts: [] };
  }
}
function saveLedger(ledger) {
  writeFileSync(LEDGER, JSON.stringify(ledger, null, 2));
  const rows = [['email', 'password', 'status', 'created_at', 'plan', 'humanize_left', 'scan_left', 'session_saved']];
  for (const a of ledger.accounts) {
    rows.push([a.email, a.password, a.status, a.created_at ?? '', a.plan ?? '', a.humanize_left ?? '', a.scan_left ?? '', a.has_session ?? false]);
  }
  writeFileSync(resolve(OUT, 'ledger.csv'), rows.map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(',')).join('\n'));
}

/** Codes already consumed by any earlier run, so a stale one can never be entered twice. */
function loadSpentCodes() {
  const spent = new Set();
  const log = resolve(ROOT, '.recon/outlook_reads.jsonl');
  if (!existsSync(log)) return spent;
  for (const line of readFileSync(log, 'utf8').split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const entry = JSON.parse(line);
      if (entry.code) spent.add(String(entry.code));
    } catch {}
  }
  return spent;
}

function codeFromOutlook(afterEpoch, budget, exclude) {
  const args = [
    '-NoProfile',
    '-ExecutionPolicy',
    'Bypass',
    '-File',
    resolve(ROOT, 'tools/outlook_code.ps1'),
    '-AfterEpoch',
    String(afterEpoch),
    '-FromHint',
    fromHint,
    '-Exclude',
    exclude,
    '-Address',
    email,
    '-WaitSeconds',
    String(Math.max(5, budget)),
  ];
  if (store) args.push('-Store', store);
  const res = spawnSync('powershell.exe', args, { encoding: 'utf8', timeout: (budget + 45) * 1000 });
  const candidate = (res.stdout || '').trim().split(/\r?\n/).filter(Boolean).pop() || '';
  return /^\d{4,8}$/.test(candidate) ? candidate : null;
}

function codeFromImap() {
  if (!process.env.AESP_MAIL_USER || !process.env.AESP_MAIL_PASSWORD) return null;
  const res = spawnSync(resolve(ROOT, '.venv\\Scripts\\python.exe'), [resolve(ROOT, 'tools/fetch_code.py')], {
    encoding: 'utf8',
    timeout: 100000,
    env: process.env,
  });
  const candidate = (res.stdout || '').trim();
  return /^\d{4,8}$/.test(candidate) ? candidate : null;
}

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = await browser.newContext({ viewport: { width: 1400, height: 950 } });
const page = await context.newPage();
await page.bringToFront();
const api = [];
page.on('response', async (res) => {
  if (!res.url().includes('/api/')) return;
  let body = null;
  try {
    body = (await res.text()).slice(0, 800);
  } catch {}
  api.push({ status: res.status(), url: res.url(), body });
});

await page.goto(`https://stealthwriter.ai/verify-email?email=${encodeURIComponent(email)}&next=%2Fdashboard%2Fhumanizer`, {
  waitUntil: 'domcontentloaded',
  timeout: 60000,
});
await page.waitForTimeout(2500);
const boxes = page.locator('input[inputmode="numeric"]');
console.log(`[verify] otp boxes: ${await boxes.count()}`);

const spent = loadSpentCodes();
let afterEpoch = Math.floor(Date.now() / 1000);

// A code only lives a few minutes: when the old one is gone, ask the site for a new one.
if (wantResend || !code) {
  const resend = page.getByRole('button', { name: /resend|send again|new code/i }).first();
  if (await resend.count()) {
    await resend.click({ timeout: 8000 }).catch(() => {});
    console.log('[verify] resend requested');
    await page.waitForTimeout(1500);
    afterEpoch = Math.floor(Date.now() / 1000) - 5;
  } else {
    console.log('[verify] no resend control found — waiting on an existing code');
  }
}

const deadline = Date.now() + waitSeconds * 1000;
let imapTried = false;
while (!code && Date.now() < deadline) {
  if (existsSync(codeFile)) {
    const candidate = readFileSync(codeFile, 'utf8').trim();
    if (/^\d{4,8}$/.test(candidate)) {
      code = candidate;
      rmSync(codeFile, { force: true });
      break;
    }
  }
  const budget = Math.min(30, Math.max(5, Math.round((deadline - Date.now()) / 1000)));
  const fromMail = codeFromOutlook(afterEpoch, budget, [...spent].join(','));
  if (fromMail) {
    code = fromMail;
    break;
  }
  if (!imapTried) {
    imapTried = true;
    const candidate = codeFromImap();
    if (candidate) {
      code = candidate;
      break;
    }
  }
  await page.waitForTimeout(1500);
}

if (!code) {
  console.error('[verify] no code available in time');
  writeFileSync(resolve(OUT, `${safe}.verify.json`), JSON.stringify({ email, status: 'code-timeout', at: new Date().toISOString(), api }, null, 2));
  await context.close();
  process.exit(3);
}
console.log(`[verify] using code ${String(code).replace(/.(?=.{2})/g, '*')}`);

const count = await boxes.count();
if (count >= code.length) {
  for (let i = 0; i < code.length; i++) {
    await boxes.nth(i).fill(code[i]).catch(async () => {
      await boxes.nth(i).press(code[i]).catch(() => {});
    });
    await page.waitForTimeout(70);
  }
} else {
  await boxes.first().fill(code);
}

await page.getByRole('button', { name: /verify/i }).first().click({ timeout: 8000 }).catch(async () => {
  await page.keyboard.press('Enter');
});
for (let i = 0; i < 25; i++) {
  await page.waitForTimeout(800);
  if (!/verify-email/.test(page.url())) break;
}

const cookies = await context.cookies('https://stealthwriter.ai');
const sessionCookie = cookies.find((c) => c.name.includes('session_token') && c.value.length > 40) || null;
const session = await page
  .evaluate(async () => {
    try {
      return await (await fetch('/api/auth/get-session', { credentials: 'include' })).json();
    } catch {
      return null;
    }
  })
  .catch(() => null);
const usageRaw = await page
  .evaluate(async () => {
    try {
      return await (await fetch('/api/usage', { credentials: 'include' })).json();
    } catch {
      return null;
    }
  })
  .catch(() => null);

const record = {
  email,
  password,
  status: sessionCookie ? 'created' : 'verify-failed',
  created_at: new Date().toISOString(),
  url: page.url(),
  has_session: Boolean(sessionCookie),
  session_email: session?.user?.email ?? null,
  expires_at: session?.session?.expiresAt ?? null,
  cookie_name: sessionCookie?.name,
  cookie_value: sessionCookie?.value,
  usage: usageRaw,
  verify_api: api.filter((c) => /verify|otp|code/i.test(c.url)),
};
writeFileSync(resolve(OUT, `${safe}.json`), JSON.stringify(record, null, 2));

const ledger = readLedger();
const index = ledger.accounts.findIndex((a) => a.email === email);
if (index >= 0) ledger.accounts[index] = { ...ledger.accounts[index], ...record };
else ledger.accounts.push(record);
saveLedger(ledger);

console.log(
  JSON.stringify({ email, status: record.status, finalUrl: record.url, session_email: record.session_email, has_session: record.has_session }, null, 2),
);
await context.close();
