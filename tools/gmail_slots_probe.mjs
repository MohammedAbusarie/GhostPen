/**
 * Check every Google mail slot (u/0..u/4) in this Brave profile for a live session.
 * Prints only which slots are signed in and, if any, the account hint — no message content.
 */
import { chromium } from 'playwright';

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = await browser.newContext({ viewport: { width: 1100, height: 800 } });
const page = await context.newPage();
const results = [];
for (const slot of [0, 1, 2, 3, 4]) {
  try {
    await page.goto(`https://mail.google.com/mail/u/${slot}/`, { waitUntil: 'domcontentloaded', timeout: 45000 });
    await page.waitForTimeout(3500);
    const url = page.url();
    const signedIn = /mail\.google\.com\/mail\/u\/\d/.test(url) && !/accounts\.google\.com/.test(url);
    let hint = '';
    if (signedIn) {
      hint = await page
        .evaluate(() => {
          const el = document.querySelector('a[aria-label*="Google Account"], a[href*="SignOutOptions"]');
          return el ? (el.getAttribute('aria-label') || '').slice(0, 60) : '';
        })
        .catch(() => '');
    }
    results.push({ slot, signedIn, hint });
    console.log(`[gmail] u/${slot}: ${signedIn ? `SIGNED IN ${hint}` : 'not signed in'} (${new URL(url).host})`);
  } catch (err) {
    console.log(`[gmail] u/${slot}: error ${String(err).slice(0, 120)}`);
    results.push({ slot, signedIn: false, hint: 'error' });
  }
}
await context.close();
const any = results.filter((r) => r.signedIn);
console.log(`[gmail] signed-in slots: ${any.length ? any.map((r) => `u/${r.slot}`).join(',') : 'none'}`);
process.exit(any.length ? 0 : 4);
