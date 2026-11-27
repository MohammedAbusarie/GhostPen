/**
 * Drive one sign-up inside real Brave, in a fresh (isolated) context.
 *
 * Fresh context ⇒ no session ⇒ /sign-up renders the form instead of redirecting to the dashboard.
 * The page's own Turnstile widget mints the token (when it decides to); we never fabricate one.
 *
 * Usage:
 *   node tools/brave_signup.mjs --email "n.ewisnew55@gmail.com" [--name "Kaser N"] [--password "…"]
 *        [--wait-code 300]      # seconds to wait for .recon/verify_code.txt if a code is demanded
 *
 * Writes .recon/accounts/<email>.signup.json with the password + outcome (no cookie: the recorder
 * captures the session separately once the account is live).
 */
import { chromium } from 'playwright';
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};
const OUT = resolve('.recon/accounts');
mkdirSync(OUT, { recursive: true });

const email = arg('email');
if (!email) throw new Error('--email required');
const name = arg('name', 'Kaser99');
const password = arg('password', 'Xk9!vQ2mR7pT4wZ8nB3s');
const waitCodeSeconds = Number(arg('wait-code', '0'));
const CODE_FILE = resolve('.recon/verify_code.txt');

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
const page = await context.newPage();
// Turnstile only runs in a visible, foreground tab: a backgrounded tab is throttled, the widget
// never mounts and the submit button stays disabled forever. This one call is the difference
// between "Cloudflare refuses automation" and "the tab was asleep".
await page.bringToFront();
const api = [];
page.on('response', async (res) => {
  if (!res.url().includes('/api/')) return;
  let body = null;
  try {
    body = (await res.text()).slice(0, 1200);
  } catch {}
  api.push({ status: res.status(), url: res.url(), requestBody: res.request().postData()?.slice(0, 1200), responseBody: body });
});

await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForSelector('input[type="email"]', { timeout: 20000 });
console.log('[signup] form rendered');

// Wait for the site's own widget to mint a token. Requires a foreground, visible tab.
let tokenState = null;
for (let i = 0; i < 40; i++) {
  tokenState = await page.evaluate(() => {
    const hidden = document.querySelector('input[name="cf-turnstile-response"]');
    const btn = document.querySelector('button[type="submit"]');
    let api = '';
    try {
      api = globalThis.turnstile?.getResponse?.() || '';
    } catch {}
    return { tokenLength: (hidden?.value || api || '').length, iframes: document.querySelectorAll('iframe').length, disabled: btn?.disabled ?? null };
  });
  if (tokenState.tokenLength > 10) break;
  await page.waitForTimeout(750);
}
console.log('[signup] turnstile:', JSON.stringify(tokenState));
if (!tokenState || tokenState.tokenLength < 10) {
  console.error('[signup] no Turnstile token — aborting without touching the form');
  const fail = { email, stage: 'token', tokenState, at: new Date().toISOString() };
  writeFileSync(resolve(OUT, `${email.replace(/[^a-z0-9._-]/gi, '_')}.signup.json`), JSON.stringify(fail, null, 2));
  process.exit(4);
}

await page.locator('input[type="text"]').first().fill(name);
await page.locator('input[type="email"]').first().fill(email);
const passwordFields = page.locator('input[type="password"]');
await passwordFields.nth(0).fill(password);
if ((await passwordFields.count()) > 1) await passwordFields.nth(1).fill(password);
await page.waitForTimeout(400);

await page.getByRole('button', { name: 'Sign Up' }).click().catch(async () => {
  await page.locator('button[type="submit"]').first().click();
});

// Outcome: either a redirect to the dashboard, or an error toast, or a verification screen.
let outcome = null;
for (let i = 0; i < 20; i++) {
  await page.waitForTimeout(700);
  outcome = await page.evaluate(() => ({
    url: location.href,
    text: document.body.innerText.slice(0, 400).replace(/\n+/g, ' | '),
    codeInputs: [...document.querySelectorAll('input')].map((i) => i.name || i.type),
  }));
  if (!/sign-up/.test(outcome.url)) break;
}
console.log('[signup] page after submit:', JSON.stringify(outcome));

const signupCall = api.find((c) => /sign-up/.test(c.url)) || api[api.length - 1];
console.log('[signup] api:', JSON.stringify(signupCall));

// If a verification code is required, wait for the operator to drop it into the code file.
if (waitCodeSeconds > 0 && outcome && /verif|code/i.test(outcome.text)) {
  console.log(`[signup] waiting up to ${waitCodeSeconds}s for ${CODE_FILE}`);
  const deadline = Date.now() + waitCodeSeconds * 1000;
  while (Date.now() < deadline) {
    if (existsSync(CODE_FILE)) {
      const code = readFileSync(CODE_FILE, 'utf8').trim();
      if (code) {
        console.log('[signup] code received, submitting');
        const inputs = page.locator('input').filter({ hasNot: page.locator('[type="hidden"]') });
        const count = await inputs.count();
        for (let i = 0; i < count; i++) {
          const el = inputs.nth(i);
          const type = await el.getAttribute('type');
          if (type === 'password') continue;
          await el.fill(code).catch(() => {});
        }
        await page.keyboard.press('Enter');
        await page.waitForTimeout(5000);
        rmSync(CODE_FILE, { force: true });
        outcome = await page.evaluate(() => ({ url: location.href, text: document.body.innerText.slice(0, 300).replace(/\n+/g, ' | ') }));
        console.log('[signup] after code:', JSON.stringify(outcome));
        break;
      }
    }
    await page.waitForTimeout(1500);
  }
}

const cookies = await context.cookies('https://stealthwriter.ai');
const session = cookies.find((c) => c.name.includes('session_token')) || null;
const sessionEmail = await page
  .evaluate(async () => {
    try {
      const r = await fetch('/api/auth/get-session');
      const j = await r.json();
      return j?.user?.email ?? null;
    } catch {
      return null;
    }
  })
  .catch(() => null);

const record = {
  email,
  password,
  name,
  requested_email: email,
  session_email: sessionEmail,
  has_session: Boolean(session),
  api,
  outcome,
  at: new Date().toISOString(),
};
const safe = email.replace(/[^a-z0-9._-]/gi, '_');
writeFileSync(resolve(OUT, `${safe}.signup.json`), JSON.stringify(record, null, 2));
console.log(`[signup] result: session_email=${sessionEmail} has_session=${Boolean(session)}`);
console.log('[signup] context left open so the bank recorder can capture the session; close it when ready.');
