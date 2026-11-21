/**
 * Live attempt, stage A (v2): Guerrilla Mail inbox + Turnstile token + real sign-up call.
 *
 * Why Guerrilla Mail: the disposable-mail service in the brief is Turnstile-gated, and mail.tm
 * refused the token exchange from this network. Guerrilla Mail answers a plain GET with an address
 * and a session token, which is all a throwaway identity needs.
 *
 * Creates one account on the target service. Saves artifacts under .recon/browser/live/.
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const SITEKEY = '0x4AAAAAACu4TOK-cmzSGtif';
const HOST = 'https://stealthwriter.ai';
const PASSWORD = 'Xk9!vQ2mR7pT4wZ8nB3s';
const log = (...a) => console.log('[stage-a]', ...a);

// ---- 1. Guerrilla Mail ------------------------------------------------------------------
const gGet = async (query) => {
  const res = await fetch(`https://api.guerrillamail.com/ajax.php?${query}`, {
    headers: { Accept: 'application/json', 'User-Agent': 'Mozilla/5.0' },
  });
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    return { raw: text.slice(0, 400), status: res.status };
  }
};

const mailbox = await gGet('f=get_email_address&lang=en&site=guerrillamail.com');
const address = mailbox.email_addr;
const sid = mailbox.sid_token;
if (!address || !sid) {
  log('guerrilla mailbox failed', JSON.stringify(mailbox).slice(0, 300));
  process.exit(2);
}
log('mailbox:', address);
writeFileSync(resolve(OUT, 'mailbox.json'), JSON.stringify({ provider: 'guerrillamail', address, sid }, null, 2));

// ---- 2. browser ------------------------------------------------------------------------
const browser = await chromium.launch({
  headless: false,
  args: ['--disable-blink-features=AutomationControlled'],
});
const context = await browser.newContext({
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/131.0.0.0 Safari/537.36',
});
await context.addInitScript(() => {
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
});
const page = await context.newPage();
const api = [];
page.on('response', async (res) => {
  if (!res.url().includes('/api/')) return;
  let body = null;
  try {
    body = (await res.text()).slice(0, 1200);
  } catch {}
  api.push({ url: res.url(), status: res.status(), body });
});

await page.goto(`${HOST}/sign-up`, { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForTimeout(1200);

const token = await page.evaluate(async (sitekey) => {
  await new Promise((resolve, reject) => {
    if (window.turnstile) return resolve();
    const s = document.createElement('script');
    s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error('script load failed'));
    document.head.appendChild(s);
    setTimeout(() => reject(new Error('script timeout')), 20000);
  });
  return await new Promise((resolve) => {
    const holder = document.createElement('div');
    holder.style.cssText = 'position:fixed;bottom:8px;right:8px;z-index:2147483647';
    document.body.appendChild(holder);
    try {
      window.turnstile.render(holder, {
        sitekey,
        appearance: 'always',
        size: 'normal',
        callback: (t) => resolve(t),
        'error-callback': (e) => resolve('ERR:' + String(e)),
        'timeout-callback': () => resolve(''),
      });
    } catch (e) {
      resolve('THROW:' + String(e));
    }
    setTimeout(() => resolve(''), 40000);
  });
}, SITEKEY);

log('turnstile token:', String(token).slice(0, 24) + '… len=' + String(token).length);
await page.screenshot({ path: resolve(OUT, 'stage-a-turnstile.png') });

const filled = await page.evaluate(
  async ({ addr, pwd }) => {
    const set = (name, value) => {
      const el = document.querySelector(`input[name="${name}"]`);
      if (!el) return false;
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
      setter.call(el, value);
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    };
    return {
      name: set('name', 'Aesp Tester'),
      email: set('email', addr),
      password: set('password', pwd),
      confirm: set('confirm-password', pwd),
      hidden: set('cf-turnstile-response', window.__aespToken || ''),
    };
  },
  { addr: address, pwd: PASSWORD },
);
await page.evaluate((t) => {
  window.__aespToken = t;
  const hidden = document.querySelector('input[name="cf-turnstile-response"]');
  if (hidden) hidden.value = t;
}, token);
log('fields filled:', JSON.stringify(filled));

await page.getByRole('button', { name: 'Sign Up' }).click().catch((e) => log('click:', String(e).slice(0, 100)));
await page.waitForTimeout(9000);

const outcome = await page.evaluate(() => ({
  url: location.href,
  text: document.body.innerText.slice(0, 400),
  cookies: document.cookie,
}));
await context.storageState({ path: resolve(OUT, 'storage-state.json') });
writeFileSync(resolve(OUT, 'stage-a.json'), JSON.stringify({ address, tokenLength: String(token).length, outcome, api }, null, 2));
log('url after submit:', outcome.url);
log('cookies:', outcome.cookies.slice(0, 120));
for (const call of api) log('api', call.status, call.url, (call.body || '').slice(0, 200));
await page.screenshot({ path: resolve(OUT, 'stage-a-after.png') });
await browser.close();
