/** Why did /humanizer render the marketing page instead of the app? */
import { chromium } from 'playwright';

const cookie = process.argv[2];
const browser = await chromium.launch({ headless: false });
const context = await browser.newContext({
  locale: 'en-US',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/158.0.0.0 Safari/537.36',
});
if (cookie) {
  await context.addCookies([
    { name: '__Secure-better-auth.session_token', value: cookie, domain: 'stealthwriter.ai', path: '/', secure: true },
  ]);
}
const page = await context.newPage();
const ses = [];
page.on('response', async (r) => {
  if (r.url().includes('/api/auth/get-session')) {
    ses.push({ status: r.status(), body: (await r.text()).slice(0, 200) });
  }
});
await page.goto('https://stealthwriter.ai/humanizer', { waitUntil: 'domcontentloaded' });
await page.waitForTimeout(6000);
const state = await page.evaluate(() => ({
  url: location.href,
  cookies: document.cookie.slice(0, 120),
  text: document.body.innerText.slice(0, 260).replace(/\n+/g, ' | '),
  buttons: [...document.querySelectorAll('button')].map((b) => (b.innerText || '').trim().slice(0, 30)).filter(Boolean),
  textareas: document.querySelectorAll('textarea').length,
}));
console.log(JSON.stringify({ state, ses }, null, 2));
await page.screenshot({ path: '.recon/browser/live/diag-humanizer.png' });
await browser.close();
