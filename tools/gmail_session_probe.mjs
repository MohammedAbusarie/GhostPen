/**
 * Is the Gmail web session in this Brave profile usable for automatic code reading?
 *
 * Prints nothing secret: only "signed in / not signed in", the account hint, and the number of
 * StealthWriter mails visible. Exit 0 signed in, 4 not signed in.
 */
import { chromium } from 'playwright';

const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
const context = await browser.newContext({ viewport: { width: 1200, height: 850 } });
const page = await context.newPage();
try {
  await page.goto('https://mail.google.com/mail/u/0/#search/from%3Astealthwriter.ai', {
    waitUntil: 'domcontentloaded',
    timeout: 60000,
  });
  await page.waitForTimeout(6000);
  const url = page.url();
  const signedIn = /mail\.google\.com\/mail\/u\/\d/.test(url) && !/accounts\.google\.com|ServiceLogin/.test(url);
  console.log(`[gmail] url-host=${new URL(url).host} signed_in=${signedIn}`);
  if (!signedIn) {
    console.log('[gmail] not signed in — codes cannot be read from the web UI');
    await context.close();
    await browser.close();
    process.exit(4);
  }
  const info = await page.evaluate(() => {
    const rows = Array.from(document.querySelectorAll('tr.zA')).slice(0, 10);
    return {
      rowCount: rows.length,
      subjects: rows.map((r) => (r.querySelector('.bog')?.textContent || r.innerText.split('\n')[0] || '').slice(0, 70)),
    };
  });
  console.log(`[gmail] messages matching from:stealthwriter.ai → ${info.rowCount}`);
  info.subjects.forEach((s, i) => console.log(`  ${i + 1}. ${s}`));
  await context.close();
  await browser.close();
  process.exit(0);
} catch (err) {
  console.log(`[gmail] error: ${String(err).slice(0, 200)}`);
  await context.close().catch(() => {});
  await browser.close();
  process.exit(5);
}
