/**
 * Step 2: wait for the Turnstile token to materialise (invisible/managed mode), and report
 * exactly what the widget is doing. Creates nothing.
 */
import { chromium } from 'playwright';
import { resolve } from 'node:path';
import { mkdirSync } from 'node:fs';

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
});
const page = await context.newPage();
await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });

const probe = () =>
  page.evaluate(() => {
    const hidden = document.querySelector('input[name="cf-turnstile-response"]');
    const frames = [...document.querySelectorAll('iframe')].map((f) => (f.src || '').slice(0, 80));
    let api = '';
    try {
      api = globalThis.turnstile?.getResponse?.() || '';
    } catch (e) {
      api = 'ERR';
    }
    return {
      hiddenValue: hidden ? hidden.value : null,
      apiResponseLength: api.length,
      iframes: frames,
      body: document.body.innerText.slice(0, 200),
    };
  });

for (const seconds of [3, 10, 20, 35, 50]) {
  await page.waitForTimeout(seconds === 3 ? 3000 : (seconds - (seconds === 10 ? 3 : seconds === 20 ? 10 : seconds === 35 ? 20 : 35)) * 1000);
  const state = await probe();
  console.log(`t~${seconds}s`, JSON.stringify(state));
  if (state.hiddenValue && state.hiddenValue.length > 10) {
    console.log('TOKEN ACQUIRED at ~' + seconds + 's');
    break;
  }
  await page.screenshot({ path: resolve(outDir, `signup-${seconds}s.png`) });
}
await browser.close();
