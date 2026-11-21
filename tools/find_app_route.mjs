/** Find the authenticated workspace route (and click path) for the humanizer. */
import { chromium } from 'playwright';

const cookie = process.argv[2];
const browser = await chromium.launch({ headless: false });
const context = await browser.newContext({
  locale: 'en-US',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/158.0.0.0 Safari/537.36',
});
await context.addCookies([
  { name: '__Secure-better-auth.session_token', value: cookie, domain: 'stealthwriter.ai', path: '/', secure: true },
]);
const page = await context.newPage();

await page.goto('https://stealthwriter.ai/humanizer', { waitUntil: 'domcontentloaded' });
await page.waitForTimeout(3000);
const btn = page.getByRole('button', { name: /continue to humanizer/i });
if (await btn.count()) {
  await btn.click().catch(() => {});
  await page.waitForTimeout(6000);
}
console.log('after click url:', page.url());
const probe = await page.evaluate(() => ({
  hasLevel: /Level/.test(document.body.innerText),
  hasScore: /Detection Score/.test(document.body.innerText),
  textareas: document.querySelectorAll('textarea').length,
  buttons: [...document.querySelectorAll('button')].map((b) => (b.innerText || '').trim().slice(0, 30)).filter(Boolean),
}));
console.log('page state:', JSON.stringify(probe));

for (const path of ['/dashboard', '/dashboard/humanizer', '/app', '/app/humanizer', '/tools/humanizer']) {
  const resp = await page.goto(`https://stealthwriter.ai${path}`, { waitUntil: 'domcontentloaded' }).catch(() => null);
  await page.waitForTimeout(2500);
  const state = await page.evaluate(() => ({
    level: /Level/.test(document.body.innerText),
    score: /Detection Score/.test(document.body.innerText),
    ta: document.querySelectorAll('textarea').length,
  }));
  console.log(path, resp?.status(), JSON.stringify(state), '->', page.url());
}
await page.screenshot({ path: '.recon/browser/live/route-probe.png' });
await browser.close();
