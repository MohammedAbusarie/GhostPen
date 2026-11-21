/**
 * Step 1 of the live attempt: inspect the sign-up page in a real (headed) Chromium.
 * Reports: form fields, buttons, whether a Turnstile token becomes available, console errors.
 * Creates nothing.
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const outDir = resolve('.recon/browser');
mkdirSync(outDir, { recursive: true });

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
    'Chrome/131.0.0.0 Safari/537.36',
});
await context.addInitScript(() => {
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
  Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
});
const page = await context.newPage();
const errors = [];
page.on('console', (m) => {
  if (m.type() === 'error') errors.push(m.text().slice(0, 200));
});

await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForTimeout(9000);

const form = await page.evaluate(() => {
  const inputs = [...document.querySelectorAll('input')].map((el) => ({
    name: el.name || el.id || '(anon)',
    type: el.type,
    placeholder: el.placeholder || '',
    autocomplete: el.autocomplete || '',
  }));
  const buttons = [...document.querySelectorAll('button')].map((el) => ({
    text: (el.innerText || '').trim().slice(0, 60),
    type: el.type,
  }));
  const turnstile = globalThis.turnstile
    ? {
        present: true,
        response: (() => {
          try {
            return globalThis.turnstile.getResponse?.() || '';
          } catch {
            return '';
          }
        })(),
      }
    : { present: false };
  return { url: location.href, inputs, buttons, turnstile, bodyText: document.body.innerText.slice(0, 600) };
});

await page.screenshot({ path: resolve(outDir, 'signup-inspect.png'), fullPage: false });
writeFileSync(resolve(outDir, 'signup-inspect.json'), JSON.stringify({ form, errors: errors.slice(-15) }, null, 2));
console.log(JSON.stringify(form, null, 2));
console.log('console errors:', errors.slice(-5));
await browser.close();
