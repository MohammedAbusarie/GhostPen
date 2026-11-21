/**
 * Capture the authenticated humanize exchange once a real session exists.
 *
 * The site's Turnstile key refuses to mint a token for automated contexts (no iframe, no callback,
 * no error — verified), so sign-in cannot be scripted from this machine. Everything AFTER sign-in
 * can. Give this script the session cookie from your own browser and it will:
 *
 *   1. open the humanizer page with that session,
 *   2. type a paragraph and press the humanize button,
 *   3. record every /api/ exchange (method, headers, body, response),
 *   4. freeze the request/response into fixtures/ and print a diff against the YAML contract paths.
 *
 * Usage:
 *   node tools/live_humanize_capture.mjs --cookie "session=…; other=…"
 *   node tools/live_humanize_capture.mjs --state .recon/browser/live/storage-state.json
 *
 * Exit codes: 0 captured · 2 not authenticated · 3 no humanize call observed
 */
import { chromium } from 'playwright';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};

const OUT = resolve('.recon/browser/live');
mkdirSync(OUT, { recursive: true });
const HOST = arg('host', 'https://stealthwriter.ai');

/** Accept the many shapes a human pastes: a bare header, "Cookie: …", a cURL line, or quotes. */
function normaliseCookie(raw) {
  if (!raw) return null;
  let text = String(raw).trim().replace(/^['"]|['"]$/g, '');
  const curlMatch = text.match(/-H\s+['"](?:cookie|Cookie):\s*([^'"]+)['"]/);
  if (curlMatch) text = curlMatch[1];
  text = text.replace(/^(?:cookie|Cookie):\s*/, '');
  return text
    .split(';')
    .map((part) => part.trim())
    .filter(Boolean)
    .filter((part) => part.includes('='))
    .join('; ');
}

const cookieHeader = normaliseCookie(arg('cookie'));
const statePath = arg('state');
const PARAGRAPH =
  arg('text') ||
  'Person re-identification across non-overlapping cameras is difficult when pedestrians are occluded. ' +
  'We introduce a visibility-guided distillation scheme that keeps a single backbone at test time and ' +
  'supervises token visibility during training. On Occluded-Duke, the method reaches 71.89% mAP.';

if (!cookieHeader && !statePath) {
  console.error('need --cookie "<cookie header>" or --state <playwright storage state>');
  process.exit(2);
}

const browser = await chromium.launch({ headless: false, args: ['--disable-blink-features=AutomationControlled'] });
const contextOptions = {
  locale: 'en-US',
  timezoneId: 'Africa/Cairo',
  userAgent:
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) ' +
    'Chrome/131.0.0.0 Safari/537.36',
};
const context = statePath
  ? await browser.newContext({ ...contextOptions, storageState: statePath })
  : await browser.newContext(contextOptions);

if (cookieHeader && !statePath) {
  const url = new URL(HOST);
  const cookies = cookieHeader.split(';').map((pair) => {
    const [name, ...rest] = pair.trim().split('=');
    const secure = name.startsWith('__Secure-') || name.startsWith('__Host-');
    return { name, value: rest.join('='), domain: url.hostname, path: '/', secure, httpOnly: false };
  });
  await context.addCookies(cookies);
}

const page = await context.newPage();
const exchanges = [];
page.on('response', async (res) => {
  if (!res.url().includes('/api/')) return;
  const req = res.request();
  let body = null;
  try {
    body = (await res.text()).slice(0, 4000);
  } catch {}
  exchanges.push({
    method: req.method(),
    url: res.url(),
    status: res.status(),
    requestHeaders: req.headers(),
    requestBody: req.postData()?.slice(0, 2000) ?? null,
    responseBody: body,
  });
});

await page.goto(`${HOST}/humanizer`, { waitUntil: 'domcontentloaded', timeout: 60000 });
await page.waitForTimeout(3500);

const authed = await page.evaluate(async () => {
  try {
    const r = await fetch('/api/auth/get-session', { method: 'GET', credentials: 'include' });
    const j = await r.json().catch(() => null);
    return { status: r.status, hasUser: Boolean(j && (j.user || j.session)) };
  } catch (e) {
    return { status: -1, error: String(e) };
  }
});
console.log('session probe:', JSON.stringify(authed));
if (!authed.hasUser) {
  console.error('NOT AUTHENTICATED — pass a fresh cookie header from your own browser session.');
  await page.screenshot({ path: resolve(OUT, 'humanize-not-authed.png') });
  await context.storageState({ path: resolve(OUT, 'storage-state.json') });
  await browser.close();
  process.exit(2);
}

// Type into whatever textarea the humanizer shows, then press the action button.
const textarea = page.locator('textarea').first();
await textarea.click({ timeout: 15000 }).catch(() => {});
await textarea.fill(PARAGRAPH).catch(async () => {
  await textarea.type(PARAGRAPH, { delay: 15 });
});
await page.waitForTimeout(600);

const candidates = ['Humanize', 'Humanize Text', 'Rewrite', 'Generate', 'Deep Scan'];
let clicked = null;
for (const label of candidates) {
  const btn = page.getByRole('button', { name: label }).first();
  if (await btn.count()) {
    await btn.click().catch(() => {});
    clicked = label;
    break;
  }
}
console.log('clicked:', clicked);
await page.waitForTimeout(20000);

await context.storageState({ path: resolve(OUT, 'storage-state.json') });
writeFileSync(resolve(OUT, 'humanize-capture.json'), JSON.stringify({ host: HOST, clicked, exchanges }, null, 2));
await page.screenshot({ path: resolve(OUT, 'humanize-after.png') });

const humanizeCalls = exchanges.filter((e) => /humaniz|refine|rewrite|scan/i.test(e.url));
console.log('\n=== candidate humanize calls ===');
for (const call of humanizeCalls) {
  console.log(call.status, call.method, call.url, '| reqBytes', call.requestBody?.length ?? 0, '| resBytes', call.responseBody?.length ?? 0);
}

if (!humanizeCalls.length) {
  console.log('\nno humanize call observed — the UI flow differs; check humanize-after.png and the full log');
  await browser.close();
  process.exit(3);
}

// Freeze the first successful exchange for the contract tests.
const primary = humanizeCalls.find((c) => c.status === 200) || humanizeCalls[0];
writeFileSync(
  resolve('fixtures', 'stealth_humanize_request.json'),
  primary.requestBody ?? '{}',
  'utf8',
);
writeFileSync(
  resolve('fixtures', 'stealth_humanize_response.json'),
  primary.responseBody ?? '{}',
  'utf8',
);
console.log('\nfixtures written: fixtures/stealth_humanize_{request,response}.json');
console.log('next: compare the decoded response keys with config/providers/stealth_web.yaml response.*');

await browser.close();
