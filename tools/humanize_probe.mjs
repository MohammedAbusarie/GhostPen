/**
 * Map the humanizer's controls, then run one humanization and record the exchange.
 * Longer sample (≥100 words) so the "under 100 words" warning does not block the call.
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const HOST = 'https://stealthwriter.ai';
const cookie = process.argv[2];
if (!cookie) {
  console.error('pass the cookie value as argv[2]');
  process.exit(2);
}

const SAMPLE =
  'Person re-identification across non-overlapping cameras is difficult when pedestrians are occluded. ' +
  'We introduce a visibility-guided distillation scheme that keeps a single backbone at test time and ' +
  'supervises token visibility during training. Occluder textures leak into the class token through ' +
  'unweighted self-attention, so the network learns shortcuts that do not generalise to new camera views. ' +
  'Our multi-stream occlusion simulation builds clean, cropped and realistically occluded views from ' +
  'offline segmentation masks, which gives a dense supervision signal at token level. A dynamic ' +
  'visibility-aware aggregation head injects a logarithmic key bias into the final transformer block and ' +
  'aggregates four shuffled partition branches on the clean path. On Occluded-Duke the method reaches ' +
  '71.89 percent mAP and 78.37 percent Rank-1, which is 8.30 points above the reproduced baseline, while ' +
  'inference stays a single forward pass at 2.527 milliseconds per image.';

const browser = await chromium.launch({ headless: false, args: ['--disable-blink-features=AutomationControlled'] });
const context = await browser.newContext({
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/158.0.0.0 Safari/537.36',
});
await context.addCookies([
  { name: '__Secure-better-auth.session_token', value: cookie, domain: 'stealthwriter.ai', path: '/', secure: true },
]);
const page = await context.newPage();
const api = [];
page.on('response', async (res) => {
  if (!res.url().includes('/api/')) return;
  let body = null;
  try {
    body = (await res.text()).slice(0, 4000);
  } catch {}
  api.push({
    method: res.request().method(),
    url: res.url(),
    status: res.status(),
    requestBody: res.request().postData()?.slice(0, 2000) ?? null,
    responseBody: body,
  });
});

await page.goto(`${HOST}/humanizer`, { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForTimeout(3000);

const controls = await page.evaluate(() =>
  [...document.querySelectorAll('button, [role="button"], a')]
    .map((el) => {
      const r = el.getBoundingClientRect();
      return {
        tag: el.tagName.toLowerCase(),
        text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40),
        x: Math.round(r.x),
        y: Math.round(r.y),
        w: Math.round(r.width),
        disabled: el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true',
      };
    })
    .filter((c) => c.w > 0 && c.text && c.y > 100),
);
console.log('controls:', JSON.stringify(controls.filter((c) => /human|rewrite|generate|check/i.test(c.text)), null, 2));

await page.locator('textarea').first().fill(SAMPLE);
await page.waitForTimeout(800);

const target = controls.find(
  (c) => /humanize/i.test(c.text) && c.y > 500 && c.w > 100 && !c.disabled,
) || controls.find((c) => /^(humanize|humanize now|humanize text)$/i.test(c.text) && !c.disabled);

console.log('clicking:', JSON.stringify(target));
if (!target) {
  await page.screenshot({ path: resolve(OUT, 'no-target.png') });
  await browser.close();
  process.exit(3);
}
await page.mouse.click(target.x + target.w / 2, target.y + 18).catch(async () => {
  await page.getByText(target.text, { exact: false }).first().click();
});
await page.waitForTimeout(25000);

writeFileSync(resolve(OUT, 'humanize-capture.json'), JSON.stringify({ controls, api }, null, 2));
await page.screenshot({ path: resolve(OUT, 'humanize-result.png'), fullPage: false });
console.log('\n=== /api/ calls ===');
for (const call of api) {
  console.log(call.status, call.method, call.url, '| req', call.requestBody?.length ?? 0, '| res', call.responseBody?.length ?? 0);
}
await context.storageState({ path: resolve(OUT, 'storage-state.json') });
await browser.close();
