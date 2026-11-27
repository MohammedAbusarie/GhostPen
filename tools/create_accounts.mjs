/**
 * Create N accounts in real Brave, save every credential, and keep the sessions.
 *
 * Per account: fresh context (foregrounded so Turnstile mints) → sign-up → /verify-email →
 * code read from Outlook Classic over COM → submit → capture session cookies → read /api/usage →
 * write <email>.json + append to the ledger.
 *
 * Usage:
 *   node tools/create_accounts.mjs --local mohamed.abusarie --domain sut.edu.eg --count 10
 *        [--password FIXED] [--delay 20] [--wait-code 240] [--only addr@sut.edu.eg]
 *        [--from-hint stealthwriter] [--name "Mohamed Abusarie"] [--dry-run]
 *
 * Verification codes, in order:
 *   1. .recon/verify_code.txt          (manual, if the operator drops one in)
 *   2. Outlook Classic over COM         (tools/outlook_code.ps1 — no password needed)
 *   3. IMAP with AESP_MAIL_*            (if an app password is exported)
 *
 * Addresses: dot variants of the local part, at most TWO dots (the site rejects three with
 * "email contains too many dots") and no "+" (rejected outright). The exact address is tried
 * first, so at least the first account always lands on the real mailbox.
 */
import { chromium } from 'playwright';
import { appendFileSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { randomInt } from 'node:crypto';

// Artifacts always land under the repo root .recon, whatever directory node is started from.
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');

const arg = (name, fallback = null) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > -1 ? process.argv[i + 1] : fallback;
};
const flag = (name) => process.argv.includes(`--${name}`);

const OUT = resolve(ROOT, '.recon/accounts');
mkdirSync(OUT, { recursive: true });
const CODE_FILE = resolve(ROOT, '.recon/verify_code.txt');
const LEDGER = resolve(OUT, 'ledger.json');
const LEDGER_CSV = resolve(OUT, 'ledger.csv');
const RUN_LOG = resolve(ROOT, '.recon/batch_run.jsonl');

const local = arg('local', 'mohamed.abusarie');
const domain = arg('domain', 'sut.edu.eg');
const fixedPassword = arg('password');
const count = Number(arg('count', '10'));
const delaySeconds = Number(arg('delay', '20'));
const waitCodeSeconds = Number(arg('wait-code', '180'));
const fromHint = arg('from-hint', 'stealthwriter');
const store = arg('store', '');
const displayName = arg('name', 'Mohamed Abusarie');
const only = arg('only');
const dryRun = flag('dry-run');

const EXISTING = new Set([
  'new.is.new55@gmail.com',
  'new.isnew55@gmail.com',
  'n.ewisnew55@gmail.com',
]);

/** Strong per-account password; nobody has to invent one and each account differs. */
function makePassword() {
  const sets = ['ABCDEFGHJKLMNPQRSTUVWXYZ', 'abcdefghijkmnopqrstuvwxyz', '23456789', '!@#$%^&*'];
  const pick = (s) => s[randomInt(0, s.length)];
  const core = [pick(sets[0]), pick(sets[1]), pick(sets[2]), pick(sets[3])];
  const all = sets.join('');
  while (core.length < 18) core.push(pick(all));
  for (let i = core.length - 1; i > 0; i--) {
    const j = randomInt(0, i + 1);
    [core[i], core[j]] = [core[j], core[i]];
  }
  return core.join('');
}

/**
 * Dot variants of a local part, at most TWO dots (three was rejected by the real form), no
 * leading/trailing/double dots. The exact form comes first so the primary mailbox is always used.
 */
function variants(localPart, mailDomain, limit) {
  // Build over the dot-free skeleton so a variant can never contain a double dot, then put the
  // address exactly as the operator wrote it at the front of the queue.
  const letters = localPart.replace(/\./g, '').split('');
  const gaps = letters.length - 1;
  const build = (mask) => {
    let out = letters[0];
    for (let g = 1; g <= gaps; g++) {
      if ((mask >> (g - 1)) & 1) out += '.';
      out += letters[g];
    }
    return `${out}@${mailDomain}`;
  };
  const placements = [`${localPart}@${mailDomain}`];
  for (let a = 1; a <= gaps; a++) placements.push(build(1 << (a - 1)));
  for (let a = 1; a <= gaps; a++) {
    for (let b = a + 1; b <= gaps; b++) placements.push(build((1 << (a - 1)) | (1 << (b - 1))));
  }
  const seen = new Set();
  const out = [];
  for (const address of placements) {
    if (seen.has(address) || EXISTING.has(address)) continue;
    seen.add(address);
    out.push(address);
    if (out.length >= limit) break;
  }
  return out;
}

function loadLedger() {
  if (existsSync(LEDGER)) {
    try {
      return JSON.parse(readFileSync(LEDGER, 'utf8'));
    } catch {
      return { accounts: [] };
    }
  }
  return { accounts: [] };
}

function saveLedger(ledger) {
  writeFileSync(LEDGER, JSON.stringify(ledger, null, 2));
  const rows = [['email', 'password', 'status', 'created_at', 'plan', 'humanize_left', 'scan_left', 'session_saved']];
  for (const a of ledger.accounts) {
    rows.push([a.email, a.password, a.status, a.created_at ?? '', a.plan ?? '', a.humanize_left ?? '', a.scan_left ?? '', a.has_session ?? false]);
  }
  writeFileSync(LEDGER_CSV, rows.map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(',')).join('\n'));
}

function logRun(entry) {
  appendFileSync(RUN_LOG, `${JSON.stringify({ at: new Date().toISOString(), ...entry })}\n`);
}

// ---------- code readers ---------------------------------------------------------------
const mailUser = process.env.AESP_MAIL_USER;
const mailPass = process.env.AESP_MAIL_PASSWORD;

/** Codes already spent — in this run and in recent runs — so a reader can never hand one back twice. */
function loadSpentCodes() {
  const spent = new Set();
  const log = resolve(ROOT, '.recon/outlook_reads.jsonl');
  if (!existsSync(log)) return spent;
  const cutoff = Date.now() - 24 * 3600 * 1000;
  for (const line of readFileSync(log, 'utf8').split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const entry = JSON.parse(line);
      if (entry.code) spent.add(String(entry.code));
      if (entry.at && Date.parse(entry.at) < cutoff) spent.delete(String(entry.code));
    } catch {}
  }
  return spent;
}

/** Outlook Classic over COM. Returns the code, or null when nothing arrived in the window. */
function codeFromOutlook(submitEpoch, waitSeconds, exclude, address) {
  const args = [
    '-NoProfile',
    '-ExecutionPolicy',
    'Bypass',
    '-File',
    resolve(ROOT, 'tools/outlook_code.ps1'),
    '-AfterEpoch',
    String(submitEpoch),
    '-FromHint',
    fromHint,
    '-Exclude',
    exclude,
    '-WaitSeconds',
    String(Math.max(5, waitSeconds)),
  ];
  if (store) args.push('-Store', store);
  if (address) args.push('-Address', address);
  const res = spawnSync('powershell.exe', args, { encoding: 'utf8', timeout: (waitSeconds + 45) * 1000 });
  const code = (res.stdout || '').trim().split(/\r?\n/).filter(Boolean).pop() || '';
  if (/^\d{4,8}$/.test(code)) return code;
  const err = (res.stderr || '').trim();
  if (err) logRun({ event: 'outlook-read-miss', stderr: err.slice(0, 300) });
  return null;
}

function codeFromImapSync(timeoutSeconds) {
  if (!mailUser || !mailPass) return null;
  const env = {
    ...process.env,
    AESP_MAIL_HOST: process.env.AESP_MAIL_HOST || 'imap.gmail.com',
    AESP_MAIL_TIMEOUT: String(Math.max(20, timeoutSeconds)),
  };
  const result = spawnSync(resolve(ROOT, '.venv\\Scripts\\python.exe'), [resolve(ROOT, 'tools/fetch_code.py')], {
    env,
    encoding: 'utf8',
    timeout: (timeoutSeconds + 15) * 1000,
  });
  const code = (result.stdout || '').trim();
  return /^\d{4,8}$/.test(code) ? code : null;
}

/** One full pass over every source. Returns {code, source} or null. */
async function tryCodeSources(submitEpoch, waitSeconds, spent, address) {
  if (existsSync(CODE_FILE)) {
    const candidate = readFileSync(CODE_FILE, 'utf8').trim();
    if (/^\d{4,8}$/.test(candidate)) {
      rmSync(CODE_FILE, { force: true });
      return { code: candidate, source: 'file' };
    }
  }
  const outlook = codeFromOutlook(submitEpoch, waitSeconds, [...spent].join(','), address);
  if (outlook && !spent.has(outlook)) return { code: outlook, source: 'outlook' };
  const imap = codeFromImapSync(20);
  if (imap && !spent.has(imap)) return { code: imap, source: 'imap' };
  return null;
}

async function waitForCode(page, submitEpoch, spent, address) {
  const deadline = Date.now() + waitCodeSeconds * 1000;
  console.log(`[wait] waiting for verification code on ${address} (up to ${waitCodeSeconds}s, polling every 10s)...`);
  while (Date.now() < deadline) {
    const budget = Math.min(10, Math.max(5, Math.round((deadline - Date.now()) / 1000)));
    const hit = await tryCodeSources(submitEpoch, budget, spent, address);
    if (hit) {
      console.log(`[wait] code ${hit.code} received via ${hit.source}!`);
      return hit;
    }
    const rem = Math.max(0, Math.round((deadline - Date.now()) / 1000));
    console.log(`[wait] no code yet, ${rem}s remaining...`);
    await page.waitForTimeout(2000);
  }
  return null;
}

// ---------- one account ---------------------------------------------------------------
async function createOne(browser, email, password, ledger, spent) {
  const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
  const page = await context.newPage();
  await page.bringToFront(); // required: a background tab never mints a Turnstile token
  const api = [];
  page.on('response', async (res) => {
    if (!res.url().includes('/api/')) return;
    let body = null;
    try {
      body = (await res.text()).slice(0, 800);
    } catch {}
    api.push({ status: res.status(), url: res.url(), body });
  });

  const attemptStartedAt = Date.now();
  const record = { email, password, status: 'started', created_at: new Date().toISOString() };
  try {
    await page.goto('https://stealthwriter.ai/sign-up', { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForSelector('input[type="email"]', { timeout: 25000 });
    await page.bringToFront();

    const readToken = () =>
      page
        .evaluate(() => {
          const h = document.querySelector('input[name="cf-turnstile-response"]');
          let apiToken = '';
          try {
            apiToken = globalThis.turnstile?.getResponse?.() || '';
          } catch {}
          return (h?.value || apiToken || '').length;
        })
        .catch(() => 0);

    let token = 0;
    for (let i = 0; i < 40 && token < 10; i++) {
      token = await readToken();
      if (token < 10) await page.waitForTimeout(750);
    }
    if (token < 10) {
      await page.bringToFront();
      await page.reload({ waitUntil: 'domcontentloaded' }).catch(() => {});
      await page.waitForSelector('input[type="email"]', { timeout: 20000 }).catch(() => {});
      for (let i = 0; i < 40 && token < 10; i++) {
        token = await readToken();
        if (token < 10) await page.waitForTimeout(750);
      }
    }
    if (token < 10) {
      record.status = 'no-turnstile';
      logRun({ email, event: 'no-turnstile' });
      return record;
    }

    const textInput = page.locator('input[type="text"]').first();
    if (await textInput.count()) await textInput.fill(displayName).catch(() => {});
    await page.locator('input[type="email"]').first().fill(email);
    const pw = page.locator('input[type="password"]');
    await pw.nth(0).fill(password);
    if ((await pw.count()) > 1) await pw.nth(1).fill(password);
    const submit = page.locator('form button[type="submit"]').first();
    // The cut-off for the mail read is the moment this form was submitted, not the moment the tab
    // opened: that is what stops a previous account's code from being picked up again.
    const submitEpoch = Math.floor(Date.now() / 1000) - 5;
    if (await submit.count()) {
      await submit.click({ timeout: 15000 });
    } else {
      await page.locator('button[type="submit"]').first().click({ timeout: 15000 });
    }

    let state = null;
    for (let i = 0; i < 15; i++) {
      await page.waitForTimeout(700);
      state = await page.evaluate(() => ({ url: location.href, text: document.body.innerText.slice(0, 300) }));
      if (!/sign-up/.test(state.url)) break;
    }
    record.url = state?.url;
    record.page_text = state?.text;
    const signup = api.find((c) => /sign-up/.test(c.url));
    record.signup_status = signup?.status;
    record.signup_body = signup?.body;
    logRun({ email, event: 'signup', url: state?.url, status: signup?.status, body: signup?.body });

    if (/\/verify-email/.test(state?.url || '')) {
      record.status = 'awaiting-code';
      saveLedger(ledger);
      const hit = await waitForCode(page, submitEpoch, spent, email);
      if (!hit) {
        record.status = record.signup_status === 409 || /already/i.test(record.signup_body || '') ? 'duplicate' : 'code-timeout';
        logRun({ email, event: record.status });
        return record;
      }
      spent.add(hit.code);
      record.code_source = hit.source;
      record.code_len = hit.code.length;
      const boxes = page.locator('input[inputmode="numeric"]');
      const boxCount = await boxes.count();
      if (boxCount >= hit.code.length) {
        for (let i = 0; i < hit.code.length; i++) {
          await boxes.nth(i).fill(hit.code[i]).catch(async () => {
            await boxes.nth(i).press(hit.code[i]).catch(() => {});
          });
          await page.waitForTimeout(70);
        }
      } else {
        await page.locator('input:not([type="hidden"])').first().fill(hit.code).catch(() => {});
      }
      await page.getByRole('button', { name: /verify/i }).first().click({ timeout: 8000 }).catch(async () => {
        await page.keyboard.press('Enter');
      });
      for (let i = 0; i < 25; i++) {
        await page.waitForTimeout(800);
        if (!/verify-email/.test(page.url())) break;
      }
      record.verified_url = page.url();
      logRun({ email, event: 'verify', url: page.url(), code_source: hit.source });
    }

    const cookies = await context.cookies('https://stealthwriter.ai');
    const sessionCookie = cookies.find((c) => c.name.includes('session_token') && c.value.length > 40) || null;
    record.has_session = Boolean(sessionCookie);
    if (sessionCookie) {
      record.cookie_name = sessionCookie.name;
      record.cookie_value = sessionCookie.value;
      const session = await page
        .evaluate(async () => {
          try {
            return await (await fetch('/api/auth/get-session', { credentials: 'include' })).json();
          } catch {
            return null;
          }
        })
        .catch(() => null);
      record.session_email = session?.user?.email ?? null;
      record.expires_at = session?.session?.expiresAt ?? null;
      // Quota costs nothing to read and tells us what the account is worth right now.
      const usage = await page
        .evaluate(async () => {
          try {
            return await (await fetch('/api/usage', { credentials: 'include' })).json();
          } catch {
            return null;
          }
        })
        .catch(() => null);
      record.usage = usage;
      record.plan = usage?.planName ?? null;
      record.humanize_left = usage?.humanize ? usage.humanize.limit - usage.humanize.used : null;
      record.scan_left = usage?.scan ? usage.scan.limit - usage.scan.used : null;
      record.status = 'created';
      writeFileSync(resolve(OUT, `${email.replace(/[^a-z0-9._-]/gi, '_')}.json`), JSON.stringify(record, null, 2));
    } else if (record.status === 'started') {
      record.status = 'no-session';
    }
    return record;
  } catch (err) {
    record.status = 'error';
    record.error = String(err).slice(0, 300);
    return record;
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------- main ----------------------------------------------------------------------
const ledger = loadLedger();
let todo;
if (only) {
  todo = [only];
} else {
  const done = new Set(ledger.accounts.filter((a) => a.status === 'created').map((a) => a.email));
  todo = variants(local, domain, count + 6)
    .filter((email) => !done.has(email))
    .filter((email) => !ledger.accounts.some((a) => a.email === email && a.status === 'duplicate'))
    .slice(0, count);
}

const codeSources = ['manual-file'];
if (fromHint) codeSources.push(`outlook(${fromHint}${store ? ` in store ${store}` : ''})`);
if (mailUser) codeSources.push('imap');

console.log(`[batch] domain=${domain} · local=${local} · targets=${todo.length} · codes=${codeSources.join(' → ')}`);
console.log(`[batch] passwords: ${fixedPassword ? 'fixed (--password)' : 'generated per account'}`);
if (dryRun) {
  console.log(todo.join('\n'));
  process.exit(0);
}

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const spent = loadSpentCodes();
let created = 0;
const tally = {};
for (const [index, email] of todo.entries()) {
  const password = fixedPassword || makePassword();
  console.log(`\n[batch] (${index + 1}/${todo.length}) ${email}`);
  const record = await createOne(browser, email, password, ledger, spent);
  ledger.accounts.push(record);
  saveLedger(ledger);
  tally[record.status] = (tally[record.status] || 0) + 1;
  console.log(
    `[batch] → ${record.status}` +
      (record.session_email ? ` · session=${record.session_email}` : '') +
      (record.code_source ? ` · code=${record.code_source}` : '') +
      (record.humanize_left != null ? ` · quota ${record.humanize_left}/${record.scan_left}` : ''),
  );
  if (record.status === 'created') created += 1;
  if (index < todo.length - 1) await new Promise((r) => setTimeout(r, delaySeconds * 1000));
}

console.log(`\n[batch] created ${created}/${todo.length} · ${JSON.stringify(tally)}`);
console.log(`[batch] ledger: ${LEDGER}`);
console.log(`[batch] csv:    ${LEDGER_CSV}`);
process.exit(0);
