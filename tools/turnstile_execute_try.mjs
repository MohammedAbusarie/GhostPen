/**
 * Last attempt at a token without human interaction: persistent profile (no automation flags),
 * the site's own widget if it mounts, plus an explicit `execute` mode render.
 * Creates nothing; only reports whether a token can be minted for the site's key.
 */
import { chromium } from 'playwright';
import { resolve } from 'node:path';
import { mkdirSync } from 'node:fs';

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const SITEKEY = '0x4AAAAAACu4TOK-cmzSGtif';
const profile = resolve('.recon/browser/profile');

const context = await chromium.launchPersistentContext(profile, {
  headless: false,
  viewport: { width: 1280, height: 900 },
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  args: ['--start-maximized'],
});
const page = context.pages()[0] || (await context.newPage());
await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });

// Does the site's own widget ever mount?
await page.waitForTimeout(6000);
const siteWidget = await page.evaluate(() => ({
  iframes: [...document.querySelectorAll('iframe')].map((f) => (f.src || 'inline').slice(0, 90)),
  hidden: document.querySelector('input[name="cf-turnstile-response"]')?.value ?? null,
  turnstile: typeof window.turnstile,
}));
console.log('site widget:', JSON.stringify(siteWidget));

// Explicit execute-mode render with the site key.
const executed = await page.evaluate(async (sitekey) => {
  const events = [];
  if (!window.turnstile) {
    await new Promise((res, rej) => {
      const s = document.createElement('script');
      s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
      s.async = true;
      s.onload = res;
      s.onerror = () => rej(new Error('blocked'));
      document.head.appendChild(s);
      setTimeout(() => rej(new Error('timeout')), 15000);
    }).catch((e) => events.push('load:' + String(e)));
  }
  if (!window.turnstile) return { events, tokenLength: 0 };
  const holder = document.createElement('div');
  holder.style.cssText = 'position:fixed;bottom:6px;right:6px;z-index:2147483647';
  document.body.appendChild(holder);
  const token = await new Promise((resolve) => {
    let id;
    try {
      id = window.turnstile.render(holder, {
        sitekey,
        execution: 'execute',
        appearance: 'always',
        callback: (t) => {
          events.push('success:' + t.length);
          resolve(t);
        },
        'error-callback': (c) => {
          events.push('error:' + c);
          resolve('');
        },
      });
      events.push('rendered:' + id);
      setTimeout(() => {
        try {
          window.turnstile.execute(id);
          events.push('execute-called');
        } catch (e) {
          events.push('execute-throw:' + String(e));
        }
      }, 1500);
    } catch (e) {
      events.push('render-throw:' + String(e));
      resolve('');
    }
    setTimeout(() => resolve(''), 45000);
  });
  return { events, tokenLength: token.length, iframes: [...document.querySelectorAll('iframe')].length };
}, SITEKEY);

console.log('execute attempt:', JSON.stringify(executed));
await page.screenshot({ path: resolve(OUT, 'turnstile-execute.png') });
await context.close();
