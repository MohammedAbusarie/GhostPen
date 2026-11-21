/**
 * Can the mailbox provider from the brief mint an address from this machine?
 * Renders its own Turnstile, reads the token, then calls POST /getEmailAddress from page context.
 * Creates one disposable mailbox (that is the point). No account anywhere else.
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ headless: false, args: ['--disable-blink-features=AutomationControlled'] });
const context = await browser.newContext({
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/131.0.0.0 Safari/537.36',
});
const page = await context.newPage();
const calls = [];
page.on('response', async (res) => {
  if (!/getEmailAddress|getInbox|moreMinutes|changeEmailAddress/.test(res.url())) return;
  let body = null;
  try {
    body = (await res.text()).slice(0, 800);
  } catch {}
  calls.push({ url: res.url(), status: res.status(), body });
});

await page.goto('https://etempmail.com/', { waitUntil: 'domcontentloaded', timeout: 60000 });

// Wait for the page's own widget to produce a token (it loads challenges.cloudflare.com).
const state = await page.evaluate(async () => {
  const read = () => {
    const hidden = document.querySelector('input[name="cf-turnstile-response"]');
    let api = '';
    try {
      api = globalThis.turnstile?.getResponse?.() || '';
    } catch {}
    return { hidden: hidden?.value || '', api, iframes: document.querySelectorAll('iframe').length };
  };
  for (let i = 0; i < 40; i++) {
    const s = read();
    if (s.hidden.length > 10 || s.api.length > 10) return { ...s, waited: i * 500, ok: true };
    await new Promise((r) => setTimeout(r, 500));
  }
  return { ...read(), waited: 20000, ok: false, turnstile: typeof globalThis.turnstile };
});
console.log('token state:', JSON.stringify(state));

let apiResult = null;
if (state.ok) {
  const token = state.hidden || state.api;
  apiResult = await page.evaluate(async (t) => {
    const body = new URLSearchParams({ cf_token: t });
    const res = await fetch('/getEmailAddress', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        'X-Requested-With': 'XMLHttpRequest',
      },
      body,
      credentials: 'include',
    });
    const text = await res.text();
    return { status: res.status, text: text.slice(0, 800) };
  }, token);
  console.log('POST /getEmailAddress:', JSON.stringify(apiResult));
} else {
  console.log('no token — the mailbox provider is challenged on this egress too');
  await page.screenshot({ path: resolve(OUT, 'etempmail-no-token.png') });
}

await page.screenshot({ path: resolve(OUT, 'etempmail-after.png') });
writeFileSync(resolve(OUT, 'etempmail-mailbox.json'), JSON.stringify({ state, apiResult, calls }, null, 2));
await context.storageState({ path: resolve(OUT, 'etempmail-state.json') });
await browser.close();
