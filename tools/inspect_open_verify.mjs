import { chromium } from 'playwright';
const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
for (const ctx of browser.contexts()) {
  for (const p of ctx.pages()) {
    if (p.url().includes('verify-email')) {
      console.log('URL:', p.url());
      const body = await p.innerText('body');
      console.log('BODY:\n' + body);
      const inputs = await p.locator('input').count();
      console.log('INPUTS:', inputs);
      const btns = await p.locator('button, a').allInnerTexts();
      console.log('BUTTONS:', btns);
    }
  }
}
process.exit(0);
