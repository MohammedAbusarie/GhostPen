/**
 * Environment check: is Turnstile usable from this network at all?
 * Uses Cloudflare's published "always passes" test sitekey (1x00000000000000000000AA) on a neutral
 * page. No account is created anywhere.
 */
import { chromium } from 'playwright';

const browser = await chromium.launch({ headless: false });
const page = await browser.newPage({ locale: 'en-US' });
await page.goto('https://example.com', { waitUntil: 'domcontentloaded' });

const result = await page.evaluate(async () => {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  await new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    s.async = true;
    s.onload = resolve;
    s.onerror = () => reject(new Error('script blocked'));
    document.head.appendChild(s);
    setTimeout(() => reject(new Error('script timeout')), 15000);
  }).catch((e) => ({ error: String(e) }));

  if (!window.turnstile) return { error: 'no turnstile object' };
  const holder = document.createElement('div');
  holder.id = 'ts';
  document.body.appendChild(holder);
  const events = [];
  const token = await new Promise((resolve) => {
    window.turnstile.render(holder, {
      sitekey: '1x00000000000000000000AA', // Cloudflare test key: always passes
      callback: (t) => {
        events.push('success:' + t.length);
        resolve(t);
      },
      'error-callback': (c) => {
        events.push('error:' + c);
        resolve('');
      },
      'timeout-callback': () => {
        events.push('timeout');
        resolve('');
      },
    });
    setTimeout(() => resolve(''), 25000);
  });
  await wait(500);
  return {
    events,
    tokenLength: token.length,
    iframes: [...document.querySelectorAll('iframe')].map((f) => (f.src || 'inline').slice(0, 80)),
    errorCodes: window.turnstile.getResponse ? 'api-present' : 'api-missing',
  };
});

console.log(JSON.stringify(result, null, 2));
await browser.close();
