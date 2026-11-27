/**
 * Probe whether an address is acceptable to the site *server-side* and whether mail for it can be
 * delivered to the Outlook profile on this machine.
 *
 * Why: the sign-up form rejects "+" client-side, but the API might not; and Exchange Online
 * delivers "+tag" mail to the base mailbox, which would give us unlimited distinct addresses on a
 * domain we can actually read. This script settles both questions with evidence instead of a guess:
 *
 *   1. open /sign-up in a foreground tab so Turnstile mints a token,
 *   2. POST /api/auth/sign-up/email directly with the raw address (bypassing the form's validation),
 *   3. if the API accepted it, poll Outlook Classic for a *new* StealthWriter mail and report it.
 *
 * Usage:
 *   node tools/probe_signup.mjs --email "mohamed.abusarie+sw2@sut.edu.eg" [--password ...] [--wait 90]
 */
import { chromium } from 'playwright';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};
const email = arg('email');
if (!email) throw new Error('--email required');
const password = arg('password', 'Probe!9xQ2mR7pT');
const name = arg('name', 'Mohamed Abusarie');
const waitSeconds = Number(arg('wait', '90'));
const hint = arg('from-hint', 'stealthwriter');

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
const page = await context.newPage();
await page.bringToFront();

const startedAt = Date.now();
await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForSelector('input[type="email"]', { timeout: 25000 });
await page.bringToFront();

const readToken = () =>
  page
    .evaluate(() => {
      const h = document.querySelector('input[name="cf-turnstile-response"]');
      let api = '';
      try {
        api = globalThis.turnstile?.getResponse?.() || '';
      } catch {}
      return h?.value || api || '';
    })
    .catch(() => '');

let token = '';
for (let i = 0; i < 40 && token.length < 10; i++) {
  token = await readToken();
  if (token.length < 10) await page.waitForTimeout(750);
}
console.log(`[probe] turnstile token: ${token.length ? `${token.length} chars` : 'MISSING'}`);
if (token.length < 10) {
  await context.close();
  await browser.close();
  process.exit(9);
}

const result = await page.evaluate(
  async ({ name, email, password, token }) => {
    const res = await fetch('/api/auth/sign-up/email', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-captcha-response': token },
      body: JSON.stringify({ name, email, password }),
      credentials: 'include',
    });
    let body = '';
    try {
      body = (await res.text()).slice(0, 600);
    } catch {}
    return { status: res.status, body };
  },
  { name, email, password, token },
);
console.log(`[probe] sign-up → HTTP ${result.status}`);
console.log(`[probe] body: ${result.body}`);
if (result.status !== 200) {
  await context.close();
  await browser.close();
  process.exit(0);
}

// Accepted server-side: now the only open question is whether mail for this address reaches us.
const minutes = Math.max(3, Math.ceil((Date.now() - startedAt) / 60000) + 3);
console.log(`[probe] waiting up to ${waitSeconds}s for a mail from ${hint} (window ${minutes}m)…`);
const mail = spawnSync(
  'powershell.exe',
  [
    '-NoProfile',
    '-ExecutionPolicy',
    'Bypass',
    '-File',
    resolve(ROOT, 'tools/outlook_code.ps1'),
    '-AfterMinutes',
    String(minutes),
    '-FromHint',
    hint,
    '-WaitSeconds',
    String(waitSeconds),
  ],
  { encoding: 'utf8', timeout: (waitSeconds + 40) * 1000 },
);
const code = (mail.stdout || '').trim().split(/\r?\n/).filter(Boolean).pop() || '';
console.log(`[probe] mail read: ${/^\d{4,8}$/.test(code) ? `CODE RECEIVED (${code.length} digits)` : 'nothing arrived'}`);
console.log(
  JSON.stringify(
    { email, api_status: result.status, api_body: result.body, mail_arrived: /^\d{4,8}$/.test(code) },
    null,
    2,
  ),
);
await context.close();
await browser.close();
