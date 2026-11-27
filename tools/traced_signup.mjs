/**
 * Fully traced sign-up attempt inside real Brave. Nothing is guessed:
 *   every request/response (method, url, headers, body, status)
 *   every console message and page error
 *   every toast / alert / validation text (role=alert, [data-sonner-toast], aria-live)
 *   DOM snapshots + screenshots before/after submit
 *
 * Output: .recon/traces/<email>-<ts>.jsonl (events) and .summary.json (what happened, in words).
 *
 * Usage:
 *   node tools/traced_signup.mjs --email "newis.new55@gmail.com" [--password KASER12345] [--submit false]
 */
import { chromium } from 'playwright';
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};
const email = arg('email');
if (!email) throw new Error('--email required');
const password = arg('password', 'KASER12345');
const doSubmit = arg('submit', 'true') !== 'false';

const DIR = resolve('.recon/traces');
mkdirSync(DIR, { recursive: true });
const stamp = new Date().toISOString().replace(/[:.]/g, '-');
const TRACE = resolve(DIR, `${email.replace(/[^a-z0-9._-]/gi, '_')}-${stamp}.jsonl`);
const SUMMARY = resolve(DIR, `${email.replace(/[^a-z0-9._-]/gi, '_')}-${stamp}.summary.json`);

const events = [];
function record(kind, payload) {
  const entry = { t: new Date().toISOString(), kind, ...payload };
  events.push(entry);
  appendFileSync(TRACE, JSON.stringify(entry) + '\n');
}

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = await browser.newContext({ viewport: { width: 1400, height: 950 } });
const page = await context.newPage();

page.on('request', (req) => {
  if (!req.url().includes('stealthwriter')) return;
  record('request', {
    method: req.method(),
    url: req.url(),
    resource: req.resourceType(),
    headers: req.headers(),
    body: (req.postData() || '').slice(0, 3000),
  });
});
page.on('response', async (res) => {
  if (!res.url().includes('stealthwriter')) return;
  let body = null;
  try {
    body = (await res.text()).slice(0, 4000);
  } catch {}
  record('response', { status: res.status(), url: res.url(), body });
});
page.on('console', (msg) => record('console', { type: msg.type(), text: msg.text().slice(0, 600) }));
page.on('pageerror', (err) => record('pageerror', { message: String(err).slice(0, 600) }));

/** Everything the page tells the user: toasts, alerts, aria-live regions, inline errors. */
async function readFeedback(label) {
  const snap = await page.evaluate(() => {
    const sel = ['[role="alert"]', '[data-sonner-toast]', '[aria-live]', '[role="status"]', '[data-radix-toast-viewport] *', '.toast', '[data-state="open"]'];
    const messages = [];
    for (const s of sel) {
      for (const el of document.querySelectorAll(s)) {
        const text = (el.innerText || '').trim().replace(/\s+/g, ' ');
        if (text) messages.push({ selector: s, text: text.slice(0, 300) });
      }
    }
    const inputs = [...document.querySelectorAll('input')].map((i) => ({
      type: i.type,
      valueLength: (i.value || '').length,
      valuePreview: i.type === 'password' ? '***' : String(i.value || '').slice(0, 60),
      ariaInvalid: i.getAttribute('aria-invalid'),
      maxlength: i.getAttribute('maxlength'),
    }));
    const submit = document.querySelector('form button[type="submit"], button[type="submit"]');
    return {
      url: location.href,
      visibility: document.visibilityState,
      hasFocus: document.hasFocus(),
      messages,
      inputs,
      submitDisabled: submit ? submit.disabled : null,
      bodySnippet: document.body.innerText.slice(0, 400).replace(/\n+/g, ' | '),
    };
  });
  record('feedback', { label, ...snap });
  return snap;
}

await page.bringToFront();
await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForSelector('input[type="email"]', { timeout: 25000 });
await page.bringToFront();

// token
let tokenLength = 0;
for (let i = 0; i < 40 && tokenLength < 10; i++) {
  tokenLength = await page.evaluate(() => {
    const h = document.querySelector('input[name="cf-turnstile-response"]');
    let api = '';
    try {
      api = globalThis.turnstile?.getResponse?.() || '';
    } catch {}
    return (h?.value || api || '').length;
  });
  if (tokenLength < 10) await page.waitForTimeout(750);
}
record('turnstile', { tokenLength });
await readFeedback('after-token');

await page.locator('input[type="text"]').first().fill('Kaser99');
await page.locator('input[type="email"]').first().fill(email);
const pw = page.locator('input[type="password"]');
await pw.nth(0).fill(password);
if ((await pw.count()) > 1) await pw.nth(1).fill(password);
const pre = await readFeedback('after-fill');

let post = null;
if (doSubmit) {
  const submit = page.locator('form button[type="submit"], button[type="submit"]').first();
  await submit.click({ timeout: 15000 }).catch((e) => record('click-error', { message: String(e).slice(0, 200) }));
  await page.waitForTimeout(3500);
  post = await readFeedback('after-submit');
}

const cookies = await context.cookies('https://stealthwriter.ai');
const session = cookies.find((c) => c.name.includes('session_token')) || null;
const signupCall = events.filter((e) => e.kind === 'response' && /sign-up/.test(e.url)).pop() || null;
const validationMessages = [...(pre.messages || []), ...((post && post.messages) || [])].map((m) => m.text);

await page.screenshot({ path: resolve(DIR, `${email.replace(/[^a-z0-9._-]/gi, '_')}-${stamp}.png`) }).catch(() => {});

const summary = {
  email,
  trace: TRACE,
  tokenLength,
  preSubmit: pre,
  postSubmit: post,
  signupResponse: signupCall,
  validationMessages: [...new Set(validationMessages)],
  hasSession: Boolean(session),
  finalUrl: page.url(),
};
writeFileSync(SUMMARY, JSON.stringify(summary, null, 2));
console.log(JSON.stringify({ email, tokenLength, validationMessages: summary.validationMessages, finalUrl: summary.finalUrl, hasSession: summary.hasSession, signup: signupCall && { status: signupCall.status, body: String(signupCall.body).slice(0, 200) } }, null, 2));

await context.close();
await browser.close();
