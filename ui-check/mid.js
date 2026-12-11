// The in-between widths: sidebar collapsed to icons (<1100px), one column below 960.
const { chromium } = require('/usr/src/app/node_modules/playwright-core');
const localFonts = require('./fonts.js');
const [BASE, EMAIL, PW, WS, OUT] = process.argv.slice(2);
(async () => {
  const b = await chromium.launch();
  for (const w of [1024, 800]) {
    const c = await b.newContext({ viewport: { width: w, height: 800 } });
    await localFonts(c);
    const p = await c.newPage();
    p.on('pageerror', e => console.log(`!! ${w} pageerror ${e.message}`));
    await p.goto(BASE + '/login');
    await p.fill('#email', EMAIL); await p.fill('#password', PW);
    await Promise.all([p.waitForURL(u => !String(u).includes('/login')), p.click('#go')]);
    for (const [name, path] of [['create', '/#create'], ['clips', '/#clips'], ['library', '/#library'],
        ['images', '/#images'], ['results', '/#results'], ['settings', '/settings#google'], ['people', '/admin']]) {
      await p.goto(BASE + '/login'); // leave the page, so the hash is read fresh
      await p.goto(BASE + path); await p.waitForTimeout(1600);
      const r = await p.evaluate(() => {
        const de = document.documentElement, W = innerWidth;
        const sw = Math.max(de.scrollWidth, document.body.scrollWidth);
        const side = document.querySelector('.side');
        return { over: sw > W + 1 ? `${sw}>${W}` : '', col: side ? side.classList.contains('col') : null };
      });
      await p.screenshot({ path: `${OUT}/t${w}-${name}.png` });
      console.log(`${w} ${name} ${r.over ? 'OVERFLOW ' + r.over : 'ok'} sidebar-collapsed=${r.col}`);
    }
    await c.close();
  }
  await b.close();
})();
