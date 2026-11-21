/**
 * Browser reconnaissance: drive a real Chromium through a scripted flow and record every
 * network exchange, so a provider's web API is reconstructed from observed traffic.
 *
 * Usage:
 *   node tools/browser_recon.mjs --slug stealth-demo --url https://stealthwriter.ai/ai-detector \
 *        --flow tools/flows/stealth-demo.json --out .recon/browser
 *
 * Flow file: list of steps
 *   {"type":"fill","selector":"textarea","value":"..."} | {"type":"click","text":"Scan for AI"}
 *   {"type":"wait","ms":4000} | {"type":"waitForResponse","match":"/api/" } | {"type":"goto","url":"..."}
 *
 * Output: <out>/<slug>.json (structured exchanges) and <out>/<slug>.har (HAR).
 * Only observation: the script never submits credentials and never solves a challenge.
 */
import { chromium } from 'playwright';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';

const args = new Map();
for (let i = 2; i < process.argv.length; i += 2) {
  const key = process.argv[i].replace(/^--/, '');
  args.set(key, process.argv[i + 1]);
}

const slug = args.get('slug') || 'recon';
const url = args.get('url');
const flowPath = args.get('flow');
const outDir = resolve(args.get('out') || '.recon/browser');
const headless = args.get('headed') !== 'true';

if (!url) {
  console.error('missing --url');
  process.exit(2);
}

const flow = flowPath ? JSON.parse(readFileSync(resolve(flowPath), 'utf8')) : [{ type: 'wait', ms: 3000 }];
mkdirSync(outDir, { recursive: true });

const UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
  'Chrome/131.0.0.0 Safari/537.36';

const exchanges = [];
const notes = [];

const browser = await chromium.launch({
  headless,
  args: ['--disable-blink-features=AutomationControlled', '--no-sandbox'],
});
const context = await browser.newContext({
  userAgent: UA,
  viewport: { width: 1366, height: 900 },
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  recordHar: { path: resolve(outDir, `${slug}.har`), content: 'embed' },
});
await context.addInitScript(() => {
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
});

const page = await context.newPage();

const pending = new Map();
page.on('request', (req) => {
  const resource = req.resourceType();
  if (!['xhr', 'fetch', 'document', 'script'].includes(resource)) return;
  const entry = {
    phase: 'request',
    resource,
    method: req.method(),
    url: req.url(),
    headers: req.headers(),
    postData: req.postData() ?? null,
    startedAt: new Date().toISOString(),
  };
  pending.set(req, entry);
  exchanges.push(entry);
});

page.on('response', async (res) => {
  const req = res.request();
  const entry = pending.get(req);
  if (!entry) return;
  let body = null;
  const type = res.headers()['content-type'] || '';
  try {
    if (type.includes('json')) {
      body = (await res.text()).slice(0, 20000);
    } else if (entry.resource === 'document') {
      body = `[html ${(await res.text()).length} bytes]`;
    }
  } catch {
    body = null;
  }
  entry.response = { status: res.status(), headers: res.headers(), body };
  pending.delete(req);
});

page.on('console', (msg) => {
  if (msg.type() === 'error') notes.push({ at: new Date().toISOString(), console: msg.text().slice(0, 400) });
});

await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 }).catch((err) => {
  notes.push({ gotoError: String(err).slice(0, 300) });
});

for (const step of flow) {
  try {
    if (step.type === 'goto') {
      await page.goto(step.url, { waitUntil: 'domcontentloaded', timeout: 60000 });
    } else if (step.type === 'fill') {
      await page.fill(step.selector, step.value, { timeout: 20000 });
    } else if (step.type === 'type') {
      await page.type(step.selector, step.value, { delay: 25, timeout: 20000 });
    } else if (step.type === 'click') {
      const target = step.selector
        ? page.locator(step.selector).first()
        : page.getByText(step.text, { exact: false }).first();
      await target.click({ timeout: 20000 });
    } else if (step.type === 'press') {
      await page.keyboard.press(step.key);
    } else if (step.type === 'wait') {
      await page.waitForTimeout(Number(step.ms) || 2000);
    } else if (step.type === 'waitForResponse') {
      await page.waitForResponse((r) => r.url().includes(step.match), { timeout: Number(step.timeout) || 30000 });
    } else if (step.type === 'screenshot') {
      await page.screenshot({ path: resolve(outDir, `${slug}-${step.name || 'shot'}.png`), fullPage: false });
    }
    notes.push({ step: step.type, ok: true, detail: step.text || step.selector || step.url || '' });
  } catch (err) {
    notes.push({ step: step.type, ok: false, error: String(err).slice(0, 300) });
  }
}

await page.waitForTimeout(1500);
await context.close();
await browser.close();

const summary = exchanges
  .filter((e) => e.response)
  .map((e) => ({
    method: e.method,
    url: e.url,
    status: e.response.status,
    contentType: e.response.headers['content-type'],
    requestBytes: e.postData ? e.postData.length : 0,
    responseSample: e.response.body ? e.response.body.slice(0, 200) : null,
  }));

writeFileSync(
  resolve(outDir, `${slug}.json`),
  JSON.stringify({ slug, url, capturedAt: new Date().toISOString(), notes, exchanges, summary }, null, 2),
);
console.log(JSON.stringify({ slug, exchanges: exchanges.length, notes: notes.slice(-8) }, null, 2));
console.log('\n=== XHR/fetch summary ===');
for (const row of summary.filter((r) => r.url.includes('/api/'))) {
  console.log(`${row.status} ${row.method} ${row.url}`);
}
console.log(`\nwritten: ${dirname(resolve(outDir, `${slug}.json`))}`);
