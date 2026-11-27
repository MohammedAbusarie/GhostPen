/** Probe: does the real Brave session produce a Turnstile token on /sign-up? */
import { chromium } from 'playwright';

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = browser.contexts()[0];
const page = await context.newPage();
await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });

const result = await page.evaluate(async () => {
  const read = () => {
    const hidden = document.querySelector('input[name="cf-turnstile-response"]');
    let api = '';
    try {
      api = globalThis.turnstile?.getResponse?.() || '';
    } catch {}
    return {
      hidden: hidden?.value || '',
      api,
      iframes: document.querySelectorAll('iframe').length,
      hasForm: Boolean(document.querySelector('input[name="email"]')),
      hasConfetti: /Sign Up/i.test(document.body.innerText),
    };
  };
  for (let i = 0; i < 30; i++) {
    const state = read();
    if (state.hidden.length > 10 || state.api.length > 10) return { ...state, waitedMs: i * 500, ok: true };
    await new Promise((r) => setTimeout(r, 500));
  }
  return { ...read(), waitedMs: 15000, ok: false };
});

console.log(JSON.stringify(result, null, 2));
await page.screenshot({ path: '.recon/browser/live/brave-signup.png' }).catch(() => {});
await page.close();
await browser.close();
