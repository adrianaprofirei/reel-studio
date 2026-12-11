// Drive and photograph every screen of the redesigned app, at 1440 and 390.
// Logs page errors, console errors, client-error beacons, horizontal overflow,
// yellow leftovers and controls whose focus is invisible.
const { chromium } = require('/usr/src/app/node_modules/playwright-core');
const localFonts = require('./fonts.js');
const [BASE, EMAIL, PW, WS, OUT] = process.argv.slice(2);
const SCRIPT = "Honnêtement, trouver quelqu'un aujourd'hui, c'est presque plus dur qu'avant. Et pourtant, "
  + "on n'a jamais eu autant de choix. On passe des soirées entières à faire défiler des profils, comme si "
  + "on choisissait un plat sur une carte. On discute deux jours, c'est léger, c'est agréable… et puis plus "
  + "rien. La personne disparaît, sans un mot. Ce qui me fatigue le plus, ce n'est pas d'être seule.";

const log = [];
const say = (s) => { log.push(s); console.log(s); };

async function audit(page, name) {
  const r = await page.evaluate(() => {
    const out = {};
    const de = document.documentElement;
    // A phone zooms out to fit a page that is too wide, and innerWidth grows
    // with it: measure against what the screen actually shows.
    const W = window.visualViewport ? Math.min(window.visualViewport.width, window.innerWidth) : window.innerWidth;
    const sw = Math.max(de.scrollWidth, document.body.scrollWidth);
    out.overflow = sw > W + 1 ? `${sw} > ${Math.round(W)}` : '';
    // Anything wider than the viewport, the usual culprit of a sideways scroll.
    const wide = [];
    for (const el of document.querySelectorAll('body *')) {
      const b = el.getBoundingClientRect();
      if (!b.width || el.closest('.back:not(.on)') || el.closest('[hidden]')) continue;
      if (b.right > W + 1 && getComputedStyle(el).position !== 'fixed' && !el.closest('.tblwrap,.seg,.m-b,.photos')) {
        wide.push((el.id ? '#' + el.id : el.tagName.toLowerCase() + '.' + [...el.classList].join('.')) + ` r=${Math.round(b.right)}`);
        if (wide.length > 6) break;
      }
    }
    out.wide = wide;
    // Yellow anywhere: the old accent. Hue 40-70, saturated, bright.
    const yellow = [];
    const hue = (c) => {
      const m = c.match(/rgba?\(([\d.]+),\s*([\d.]+),\s*([\d.]+)(?:,\s*([\d.]+))?/); if (!m) return null;
      if (m[4] !== undefined && Number(m[4]) < 0.15) return null;
      let [r, g, b] = [m[1], m[2], m[3]].map(x => x / 255);
      const mx = Math.max(r, g, b), mn = Math.min(r, g, b), d = mx - mn;
      if (d < 0.25 || mx < 0.5) return null;
      let h = mx === r ? ((g - b) / d) % 6 : mx === g ? (b - r) / d + 2 : (r - g) / d + 4;
      h = (h * 60 + 360) % 360;
      return h;
    };
    for (const el of document.querySelectorAll('body *')) {
      if (!el.getClientRects().length) continue;
      const cs = getComputedStyle(el);
      for (const p of ['color', 'backgroundColor', 'borderTopColor']) {
        const h = hue(cs[p]);
        if (h !== null && h >= 42 && h <= 68) { yellow.push(`${el.tagName.toLowerCase()}.${[...el.classList].join('.')} ${p}=${cs[p]}`); break; }
      }
      if (yellow.length > 5) break;
    }
    out.yellow = yellow;
    // Dark page-level surfaces: the old theme. Big boxes with a dark background
    // that are not meant to be dark (buttons, video, overlays are fine).
    const dark = [];
    for (const el of document.querySelectorAll('body, .app, .side, .main, .page, .panel, .modal, .tile, .lrow, .reel, .wc, .rrow, .vrow, .sb, .notice, .stats, .seg, .inp, .ta')) {
      if (!el.getClientRects().length) continue;
      const m = getComputedStyle(el).backgroundColor.match(/rgba?\(([\d.]+),\s*([\d.]+),\s*([\d.]+)(?:,\s*([\d.]+))?/);
      if (!m || (m[4] !== undefined && Number(m[4]) < 0.5)) continue;
      const lum = (0.2126 * m[1] + 0.7152 * m[2] + 0.0722 * m[3]) / 255;
      if (lum < 0.35) dark.push(`${el.tagName.toLowerCase()}.${[...el.classList].join('.')}`);
    }
    out.dark = dark.slice(0, 6);
    return out;
  });
  const bits = [];
  if (r.overflow) bits.push(`OVERFLOW ${r.overflow} ${r.wide.join(', ')}`);
  if (r.yellow.length) bits.push(`YELLOW ${r.yellow.join(' | ')}`);
  if (r.dark.length) bits.push(`DARK ${r.dark.join(', ')}`);
  if (bits.length) say(`  !! ${name}: ${bits.join(' ;; ')}`);
}

async function focusAudit(page, name, presses = 25) {
  const bad = [];
  await page.evaluate(() => { document.activeElement && document.activeElement.blur && document.activeElement.blur(); });
  for (let i = 0; i < presses; i++) {
    await page.keyboard.press('Tab');
    const r = await page.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return null;
      const cs = getComputedStyle(el);
      const ring = (cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0) || (cs.boxShadow && cs.boxShadow !== 'none');
      // A checkbox drawn by its sibling shows focus there.
      let sib = false;
      if (el.matches('input[type=checkbox]') && el.nextElementSibling) {
        const s2 = getComputedStyle(el.nextElementSibling);
        sib = (s2.outlineStyle !== 'none' && parseFloat(s2.outlineWidth) > 0);
      }
      const b = el.getBoundingClientRect();
      return { id: el.id || (el.tagName.toLowerCase() + '.' + [...el.classList].join('.')), ring: ring || sib,
               visible: b.width > 0 && b.height > 0, text: (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 30) };
    });
    if (r && !r.ring && r.visible) bad.push(`${r.id} "${r.text}"`);
  }
  if (bad.length) say(`  !! focus ${name}: no ring on ${[...new Set(bad)].join(' | ')}`);
}

async function run(viewport, tag) {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport, deviceScaleFactor: 1,
    hasTouch: tag === 'm', isMobile: tag === 'm' });
  await localFonts(ctx);
  const page = await ctx.newPage();
  page.on('pageerror', e => say(`  !! [${tag}] pageerror: ${e.message}`));
  page.on('console', m => { if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) say(`  !! [${tag}] console: ${m.text()}`); });
  page.on('request', r => {
    if (r.url().includes('/api/client-error')) {
      const d = r.postData() || '';
      if (!d.includes('zip-click')) say(`  !! [${tag}] client-error ${d.slice(0, 300)}`);
    }
  });
  const shot = async (name, fn, full = false) => {
    try {
      if (fn) await fn();
      await page.waitForTimeout(500);
      await page.evaluate(() => document.querySelectorAll('#toasts > *').forEach(t => t.remove()));
      await page.screenshot({ path: `${OUT}/${tag}-${name}.png`, fullPage: full });
      await audit(page, `${tag}-${name}`);
      say(`ok ${tag}-${name}`);
    } catch (e) { say(`FAIL ${tag}-${name}: ${e.message.split('\n')[0]}`); }
  };
  const step = async (name, fn) => {
    try { await fn(); say(`ok step ${tag} ${name}`); }
    catch (e) { say(`FAIL step ${tag} ${name}: ${e.message.split('\n')[0]}`); }
  };
  const esc = async () => { await page.keyboard.press('Escape'); await page.waitForTimeout(250); };
  const desk = tag === 'd';
  const nav = async (t) => {
    if (desk) await page.click(`.side [data-t="${t}"]`);
    else { await page.click('#mMenu'); await page.waitForSelector('#navSheet.on'); await page.click(`#navSheet [data-t="${t}"]`); }
    await page.waitForTimeout(900);
  };

  await shot('01-login', async () => { await page.goto(BASE + '/login'); });
  {
    // load() resolves to the faces it actually loaded; check() would say true
    // for a family that was never declared at all.
    const f = await page.evaluate(async () => [
      (await document.fonts.load('600 16px Inter')).length > 0,
      (await document.fonts.load('400 13px "JetBrains Mono"')).length > 0]);
    say(f[0] && f[1] ? `ok   [${tag}] fonts: Inter and JetBrains Mono loaded` : `FAIL [${tag}] fonts: Inter ${f[0]}, JetBrains Mono ${f[1]}`);
  }
  await page.fill('#email', EMAIL); await page.fill('#password', PW);
  await Promise.all([page.waitForURL(u => !String(u).includes('/login')), page.click('#go')]);
  await shot('02-workspaces', async () => { await page.waitForSelector('#wsGrid .wc'); await page.waitForTimeout(900); }, true);
  if (desk) {
    await focusAudit(page, 'workspaces');
    await shot('03-ws-switcher', async () => { await page.click('#wswBtn'); await page.waitForSelector('#wsw.open'); });
    await esc();
    await shot('04-user-menu', async () => { await page.click('#userBtn'); await page.waitForSelector('#userMenu.open'); });
    await esc();
  }
  await step('open workspace', async () => {
    await page.click(`.wc[data-ws="${WS}"] [data-open]`);
    await page.waitForTimeout(900);
  });
  await shot('05-create-single', async () => { await nav('create'); await page.waitForSelector('#modelBtn .nm'); }, true);
  if (desk) await focusAudit(page, 'create', 30);
  await shot('06-model-menu', async () => { await page.click('#modelBtn'); await page.waitForSelector('#modelMenu.open .mcard'); }, desk);
  await step('pick a model', async () => { await page.locator('#modelCards .mcard').nth(1).click(); });
  await shot('07-create-batch', async () => { await page.click('#genModes [data-g="batch"]'); }, true);
  await shot('08-create-long', async () => {
    await page.click('#genModes [data-g="long"]');
    await page.click('#lrPickPhoto'); await page.waitForSelector('#pickBody .ptile');
    await page.locator('#pickBody .ptile').nth(2).click();
    await page.fill('#lrScript', SCRIPT); await page.click('#lrSplit');
    await page.waitForSelector('#lrSegs .lrseg');
  }, true);
  await step('move a line down and remove one', async () => {
    await page.click('#lrSegs [data-dn="0"]');
    await page.click('#lrSegs [data-rm="1"]');
  });
  await shot('09-photo-picker', async () => {
    await page.click('#lrPickPhoto'); await page.waitForSelector('#pickModal.on #pickBody .ptile');
  });
  await step('picker search', async () => { await page.fill('#pickSearch', 'claire'); await page.waitForTimeout(600); });
  await page.click('#pickCancel');
  await shot('10-feed-reels', async () => { await page.click('#feedTabs [data-f="reels"]'); }, true);
  await shot('10b-rewrite-line', async () => {
    const btn = page.locator('#lrList [data-lpart]').first();
    await btn.waitFor({ timeout: 8000 });
    await btn.click();
    await page.waitForSelector('#dlg.on #dlgArea:not([hidden])');
    const was = await page.inputValue('#dlgArea');
    if (!was.trim()) throw new Error('the dialog does not show the clip\'s line');
  });
  await step('rewrite line: send the new words', async () => {
    await page.fill('#dlgArea', `Une phrase dite autrement (${tag}), sans aucun nom connu.`);
    const resp = page.waitForResponse(r => /api\/longreels\/[0-9a-f]+\/parts\//.test(r.url()));
    await page.click('#dlgYes');
    const r = await resp;
    if (r.status() !== 200) throw new Error('rewrite answered ' + r.status() + ' ' + (await r.text()).slice(0, 200));
  });
  await shot('11-feed-batches', async () => { await page.click('#feedTabs [data-f="batches"]'); });
  await shot('12-feed-clips', async () => { await page.click('#feedTabs [data-f="clips"]'); }, true);
  await page.click('#feedTabs [data-f="all"]');
  await step('single mode + voice-over picker', async () => {
    await page.click('#genModes [data-g="single"]');
    await page.click('#fromTexts'); await page.waitForSelector('#pickModal.on .text');
  });
  await shot('13-voiceover-picker');
  await step('choose a voice-over', async () => { await page.locator('#pickBody .text').first().click(); });

  await shot('14-clips', async () => { await nav('reels'); await page.waitForSelector('#list [data-j]'); }, true);
  if (desk) {
    await focusAudit(page, 'clips', 40);
    await shot('15-clip-hover', async () => {
      await page.locator('#list .tile[data-job]').first().hover(); await page.waitForTimeout(1200);
    });
    await shot('16-sort-menu', async () => { await page.click('#sortBtn'); await page.waitForSelector('#sortMenu.open'); });
    await step('sort by name', async () => { await page.click('#sortMenu [data-s="name"]'); await page.waitForTimeout(700); });
    await shot('17-remove-menu', async () => { await page.click('#rmBtn'); await page.waitForSelector('#rmMenu.open'); });
    await esc();
  }
  await shot('18-clips-selected', async () => {
    const boxes = page.locator('#list [data-j] input[type=checkbox]');
    await boxes.nth(0).check({ force: true });
    await boxes.nth(2).click({ force: true, modifiers: ['Shift'] });
    await page.waitForSelector('#selbar:not([hidden])');
  }, true);
  await shot('19-combine', async () => { await page.click('#selLong'); await page.waitForSelector('#lrModal.on'); });
  await step('combine reorder', async () => { await page.click('#lrcList [data-cdn="0"]'); });
  await esc();
  await shot('19b-style-picker', async () => {
    await page.click('#selStyle'); await page.waitForSelector('#styleModal.on #styleGrid .sttile');
    await page.waitForFunction(() => [...document.querySelectorAll('#styleGrid img')].every(i => i.complete && i.naturalWidth > 0));
  });
  await step('style picker: hover plays the loop, pick Neon, re-render', async () => {
    if (desk) {
      const t = page.locator('#styleGrid .sttile').nth(6);
      await t.hover(); await page.waitForTimeout(1200);
      const playing = await t.evaluate(el => { const v = el.querySelector('video'); return !!v && !v.paused && v.currentTime > 0; });
      if (!playing) throw new Error('the hovered preview does not play');
    }
    await page.click('#styleGrid .sttile:has(input[value="neon"])');
    // No network in staging: the restyle waits out one n8n timeout (30s), then
    // reports every clip as skipped. The modal must still close and say so.
    const t0 = Date.now();
    const resp = page.waitForResponse(r => r.url().includes('api/jobs/restyle'), { timeout: 120000 });
    await page.click('#styleGo');
    const r = await resp;
    console.log(`   restyle answered ${r.status()} in ${((Date.now() - t0) / 1000).toFixed(1)}s: ${(await r.text()).slice(0, 300)}`);
    await page.waitForFunction(() => !document.querySelector('#styleModal.on') || document.querySelector('#styleErr').textContent, null, { timeout: 10000 });
    const err = await page.textContent('#styleErr');
    if (err) throw new Error('the picker says: ' + err);
  });
  await step('workspace caption style button', async () => {
    await page.click('#wsStyleBtn'); await page.waitForSelector('#styleModal.on #styleGrid .sttile');
    await page.click('#styleGrid .sttile:has(input[value="comic"])');
    await page.click('#styleGo'); await page.waitForFunction(() => !document.querySelector('#styleModal.on'));
    const label = (await page.textContent('#wsStyleBtn b')).trim();
    if (label !== 'Comic') throw new Error('the button says ' + label);
    await page.click('#wsStyleBtn'); await page.waitForSelector('#styleModal.on');
    if (!(await page.isChecked('#styleGrid input[value="comic"]'))) throw new Error('reopened picker lost the choice');
    await page.click('#styleCancel');
  });
  await page.click('#selNone').catch(() => {});
  await shot('20-preview', async () => {
    const t = page.locator('#list [data-j]').filter({ hasText: 'lea-window' });
    if (desk) { await t.hover(); await t.locator('[data-act="pv"]').click(); }
    else await t.locator('[data-act="pv"]').click();
    await page.waitForSelector('#modal.on');
  });
  await esc();
  await shot('21-caption-editor', async () => {
    const t = page.locator('#list [data-j]').filter({ hasText: 'lea-window' });
    if (desk) await t.hover();
    await t.locator('[data-act="edit"]').click();
    await page.waitForSelector('#capModal.on #capWords .w');
  });
  await step('edit a word and cancel', async () => {
    await page.locator('#capWords .w b').first().click();
    await page.keyboard.type('X');
    await page.click('#capCancel'); await page.waitForSelector('#dlg.on');
    await page.click('#dlgYes'); await page.waitForTimeout(300);
  });
  if (desk) {
    await shot('22-clips-list', async () => { await page.click('#viewSeg [data-view="list"]'); }, true);
    await page.click('#viewSeg [data-view="grid"]');
  }
  await shot('23-library', async () => { await nav('rlib'); await page.waitForSelector('#photoGrid .tile'); }, true);
  await step('library select + use in create', async () => {
    await page.locator('#photoGrid .tile input[type=checkbox]').first().check({ force: true });
    await page.waitForSelector('#imgSel:not([hidden])');
  });
  await shot('24-library-selected');
  await shot('25-voiceovers', async () => { await page.click('#libTabs [data-l="texts"]'); await page.waitForSelector('#voList .vrow'); }, true);
  await shot('26-pictures', async () => { await nav('ipics'); await page.waitForSelector('#picGrid .tile'); }, true);
  await shot('27-images-edit', async () => { await nav('images'); await page.waitForSelector('#imgModelCards .mcard'); }, true);
  await shot('28-images-create', async () => { await page.click('#imgModes [data-i="text"]'); });
  await shot('29-results', async () => { await nav('iresults'); await page.waitForSelector('#imgList .rrow'); }, true);
  await shot('30-compare', async () => { await page.locator('#imgList [data-icmp]').first().click(); await page.waitForSelector('#cmpModal.on'); });
  await esc();
  await shot('31-palette', async () => {
    if (desk) await page.click('#cmdHint'); else await page.click('#mSearch');
    await page.waitForSelector('#palette.on');
  });
  await step('palette search + arrows', async () => {
    await page.keyboard.type('pic'); await page.keyboard.press('ArrowDown');
  });
  await shot('32-palette-search');
  await esc();
  await shot('33-shortcuts', async () => {
    if (desk) { await page.keyboard.press('?'); }
    else { await page.click('#mSearch'); await page.waitForSelector('#palette.on'); await page.fill('#cmdQ', 'Keyboard'); await page.keyboard.press('Enter'); }
    await page.waitForSelector('#keysModal.on');
  });
  await esc();
  await shot('34-password', async () => {
    if (desk) { await page.click('#userBtn'); await page.click('#pwBtn'); }
    else { await page.click('#mMenu'); await page.click('#navSheet [data-sh="pw"]'); }
    await page.waitForSelector('#pwModal.on');
    await page.fill('#np', 'short');
  });
  await esc();
  if (!desk) {
    await shot('35-ws-sheet', async () => { await page.click('#mWs'); await page.waitForSelector('#wsSheet.on'); });
    await esc();
    await shot('36-nav-sheet', async () => { await page.click('#mMenu'); await page.waitForSelector('#navSheet.on'); });
    await esc();
  }
  await shot('37-template', async () => {
    await nav('create'); await page.click('#genModes [data-g="batch"]');
    await page.click('#tplEdit'); await page.waitForSelector('#wsTplModal.on');
  });
  await esc();
  await shot('38-new-workspace', async () => {
    await page.keyboard.press('Escape'); await page.waitForTimeout(400);
    if (desk) await page.keyboard.press('n'); else { await page.click('#mWs'); await page.click('#wsSheetList [data-new]'); }
    await page.waitForSelector('#dlg.on');
  });
  await esc();
  await shot('39-settings', async () => { await page.goto(BASE + '/settings'); await page.waitForSelector('#tplLen:not(:empty)'); }, true);
  if (desk) await focusAudit(page, 'settings', 20);
  await shot('39b-settings-google', async () => { await page.click('#tGc'); await page.waitForSelector('#pGc:not([hidden])'); }, true);
  await step('settings tabs by keyboard + hash', async () => {
    await page.keyboard.press('ArrowLeft');
    if (await page.locator('#pTpl').isHidden()) throw new Error('arrow did not switch tabs');
    await page.goto(BASE + '/settings#google');
    await page.waitForSelector('#pGc:not([hidden])');
  });
  await step('template preview + insert', async () => {
    await page.click('#tTpl');
    await page.click('#tplPreview'); await page.waitForSelector('#tplOut:not([hidden])');
    await page.click('#tplInsert');
  });
  if (desk) {
    await shot('39c-settings-user-menu', async () => { await page.click('#userBtn'); await page.waitForSelector('#userMenu.open'); });
    await esc();
  } else {
    await shot('39c-settings-sheet', async () => { await page.click('#mMenu'); await page.waitForSelector('#navSheet.on'); });
    await esc();
  }
  await shot('40-people', async () => { await page.goto(BASE + '/admin'); await page.waitForSelector('#users tr[data-u]'); }, true);
  if (desk) await focusAudit(page, 'people', 24);
  await shot('40b-add-person', async () => { await page.click('#addBtn'); await page.waitForSelector('#addModal.on'); });
  await step('add person: validation', async () => {
    await page.click('#addUser');
    if (!(await page.textContent('#uErr')).trim()) throw new Error('no validation message');
  });
  await esc();
  await shot('40c-reset-password', async () => {
    await page.locator('#users tr', { hasText: 'maria@' }).locator('[data-do="pw"]').click();
    await page.waitForSelector('#dlg.on');
  });
  await page.click('#dlgNo');
  await step('deep link ./#clips', async () => {
    await page.goto(BASE + '/#clips');
    await page.waitForSelector('#tabReels:not([hidden]) #list [data-j]');
    if ((await page.evaluate(() => location.hash))) throw new Error('hash was not dropped');
  });
  await step('deep link ./#search', async () => {
    await page.goto(BASE + '/#search'); await page.waitForSelector('#palette.on'); await esc();
  });
  await browser.close();

  // A first sign-in: the password change happens in the sign-in card.
  const b2 = await chromium.launch();
  const c2 = await b2.newContext({ viewport, hasTouch: tag === 'm', isMobile: tag === 'm' });
  await localFonts(c2);
  const p2 = await c2.newPage();
  p2.on('pageerror', e => say(`  !! [${tag}] pageerror (first sign-in): ${e.message}`));
  const shot2 = async (name, full) => {
    await p2.waitForTimeout(400);
    await p2.screenshot({ path: `${OUT}/${tag}-${name}.png`, fullPage: !!full });
    await audit(p2, `${tag}-${name}`);
    say(`ok ${tag}-${name}`);
  };
  try {
    await p2.goto(BASE + '/login');
    await p2.click('#go');
    if (!(await p2.textContent('#err')).trim()) throw new Error('empty sign-in gave no message');
    await p2.fill('#email', `first-${tag}@example.com`); await p2.fill('#password', 'wrong-password-1');
    await p2.click('#go'); await p2.waitForFunction(() => document.getElementById('err').textContent.trim());
    await shot2('41-login-wrong');
    await p2.fill('#password', 'temporary-pw-123'); await p2.click('#go');
    await p2.waitForSelector('#chg:not([hidden])');
    await p2.fill('#np', 'short');
    await shot2('42-first-signin-change');
    await p2.fill('#np', 'a-new-password-77'); await p2.fill('#np2', 'a-new-password-7');
    await p2.click('#chgGo'); await p2.waitForFunction(() => document.getElementById('chgErr').textContent.trim());
    await shot2('43-first-signin-mismatch');
    await p2.fill('#np2', 'a-new-password-77');
    await Promise.all([p2.waitForURL(u => !String(u).includes('/login')), p2.click('#chgGo')]);
    await p2.waitForSelector('#firstRun:not([hidden])');
    await shot2('44-first-run');
    if (await p2.locator('#pwModal.on').count()) throw new Error('still forced after changing it');
    say(`ok step ${tag} first sign-in changed its password and landed in the app`);
  } catch (e) { say(`FAIL step ${tag} first sign-in: ${e.message.split('\n')[0]}`); }
  await b2.close();
}

(async () => {
  await run({ width: 1440, height: 900 }, 'd');
  await run({ width: 390, height: 844 }, 'm');
  require('fs').writeFileSync(`${OUT}/log.txt`, log.join('\n') + '\n');
})();
