/**
 * Turnstile diagnostic: can this automation context mint a token for the site's key at all?
 * Reports widget state, error codes, iframes, and whether a token appears. Creates nothing.
 */
import { chromium } from 'playwright';
import { resolve } from 'node:path';
import { mkdirSync, writeFileSync } from 'node:fs';

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const SITEKEY = '0x4AAAAAACu4TOK-cmzSGtif';

const browser = await chromium.launch({ headless: false, args: ['--disable-blink-features=AutomationControlled'] });
const context = await browser.newContext({
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/131.0.0.0 Safari/537.36',
});
const page = await context.newPage();
await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForTimeout(1000);

const report = await page.evaluate(async (sitekey) => {
  const events = [];
  const loadScript = () =>
    new Promise((resolve, reject) => {
      if (window.turnstile) return resolve('already');
      const s = document.createElement('script');
      s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=__tsReady';
      s.async = true;
      window.__tsReady = () => resolve('loaded');
      s.onerror = () => reject(new Error('script blocked'));
      document.head.appendChild(s);
      setTimeout(() => reject(new Error('timeout')), 15000);
    });

  let loaded;
  try {
    loaded = await loadScript();
  } catch (e) {
    return { loaded: 'failed: ' + String(e), events };
  }

  const holder = document.createElement('div');
  holder.style.cssText = 'position:fixed;inset:auto 8px 8px auto;z-index:2147483647;background:#fff';
  document.body.appendChild(holder);

  const token = await new Promise((resolve) => {
    let widgetId;
    try {
      widgetId = window.turnstile.render(holder, {
        sitekey,
        appearance: 'always',
        size: 'normal',
        callback: (t) => {
          events.push({ type: 'success', len: t.length });
          resolve(t);
        },
        'error-callback': (code) => {
          events.push({ type: 'error', code });
          resolve('');
        },
        'expired-callback': () => events.push({ type: 'expired' }),
        'timeout-callback': () => {
          events.push({ type: 'timeout' });
          resolve('');
        },
      });
      events.push({ type: 'rendered', widgetId });
    } catch (e) {
      events.push({ type: 'render-throw', detail: String(e) });
      resolve('');
    }
    setTimeout(() => resolve(''), 30000);
  });

  const iframes = [...document.querySelectorAll('iframe')].map((f) => (f.src || 'inline').slice(0, 100));
  return { loaded, events, tokenLength: token.length, iframes, html: holder.innerHTML.slice(0, 300) };
}, SITEKEY);

console.log(JSON.stringify(report, null, 2));
writeFileSync(resolve(OUT, 'turnstile-diagnostic.json'), JSON.stringify(report, null, 2));
await page.screenshot({ path: resolve(OUT, 'turnstile-diagnostic.png') });
await browser.close();
