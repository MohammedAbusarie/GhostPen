/**
 * Run one real humanization and capture the exchange.
 * Handles the marketing→app swap, waits for hydration, targets the action button inside the editor.
 */
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const HOST = 'https://stealthwriter.ai';
const cookie = process.argv[2];
if (!cookie) throw new Error('pass cookie as argv[2]');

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
    body = (await res.text()).slice(0, 8000);
  } catch {}
  api.push({
    method: res.request().method(),
    url: res.url(),
    status: res.status(),
    requestBody: res.request().postData() ?? null,
    responseBody: body,
  });
});

const ROUTE = process.argv[3] || "/dashboard/humanizer";
await page.goto(`${HOST}${ROUTE}`, { waitUntil: 'domcontentloaded', timeout: 60000 });

// The app hydrates into the workspace; wait for the editor chrome, not just a textarea.
let ready = false;
for (let i = 0; i < 40; i++) {
  const state = await page.evaluate(() => ({
    hasTextarea: Boolean(document.querySelector('textarea')),
    appText: /Level|Detection Score|Free Plan/i.test(document.body.innerText),
    continueBtn: [...document.querySelectorAll('button')]
      .filter((b) => /continue to humanizer/i.test(b.innerText || ''))
      .map((b) => !b.disabled)[0],
  }));
  if (state.hasTextarea && state.appText) {
    ready = true;
    break;
  }
  if (state.continueBtn) {
    await page.getByRole('button', { name: /continue to humanizer/i }).click().catch(() => {});
  }
  await page.waitForTimeout(700);
}
console.log('app ready:', ready);

await page.locator('textarea').first().fill(SAMPLE);
await page.waitForTimeout(700);

const buttons = await page.evaluate(() =>
  [...document.querySelectorAll('button')]
    .map((b) => {
      const r = b.getBoundingClientRect();
      return {
        text: (b.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40),
        x: Math.round(r.x + r.width / 2),
        y: Math.round(r.y + r.height / 2),
        w: Math.round(r.width),
        h: Math.round(r.height),
        disabled: b.disabled || b.getAttribute('aria-disabled') === 'true',
        inMain: Boolean(b.closest('main')) || r.x > 200,
      };
    })
    .filter((b) => b.w > 40 && b.h > 20),
);
console.log('buttons:', JSON.stringify(buttons, null, 2));

const candidates = buttons.filter((b) => /^(humanize|humanize now|humanize text|generate|rewrite)/i.test(b.text) && !b.disabled);
const pick = candidates.sort((a, b) => b.y - a.y)[0];
console.log('picked:', JSON.stringify(pick));
if (!pick) {
  await page.screenshot({ path: resolve(OUT, 'no-button.png'), fullPage: true });
  writeFileSync(resolve(OUT, 'humanize-capture.json'), JSON.stringify({ buttons, api }, null, 2));
  await browser.close();
  process.exit(3);
}

await page.mouse.click(pick.x, pick.y);
await page.waitForTimeout(30000);

writeFileSync(resolve(OUT, 'humanize-capture.json'), JSON.stringify({ buttons, api }, null, 2));
await page.screenshot({ path: resolve(OUT, 'humanize-result.png') });
console.log('\n=== /api/ calls ===');
for (const call of api) {
  console.log(call.status, call.method, call.url, '| req', call.requestBody?.length ?? 0, '| res', call.responseBody?.length ?? 0);
}
await context.storageState({ path: resolve(OUT, 'storage-state.json') });
await browser.close();
