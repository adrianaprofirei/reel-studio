'use strict';
/* ============================================================================
   captions — dashboard
   ----------------------------------------------------------------------------
   Three views: the workspace index, and inside a workspace the Create /
   Library / Reels sections. Nothing about a workspace's contents is fetched or
   rendered until one is picked.

   House rules in here:
     · No alert / confirm / prompt. They freeze the page and look unfinished.
       Everything goes through toast() and ask().
     · Anything that can fail says so in a toast with the server's own words.
       The server writes better errors than we can guess at.
     · Polling stops when the tab is hidden. A page left open overnight used to
       make ~7,000 requests for nothing.
   ========================================================================= */

/* A crash in here used to be invisible from the server: the page half works,
   nothing appears in any log, and the only symptom is a control that does
   nothing when clicked. Report it instead — throttled server-side. */
function report(where, err) {
  try {
    navigator.sendBeacon
      ? navigator.sendBeacon('api/client-error', new Blob([JSON.stringify(
          { where, message: String(err && err.message || err), stack: String(err && err.stack || '') })],
          { type: 'application/json' }))
      : fetch('api/client-error', { method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ where, message: String(err), stack: '' }) });
  } catch { /* reporting must never itself throw */ }
}
window.addEventListener('error', (e) => report('window.onerror', e.error || e.message));
window.addEventListener('unhandledrejection', (e) => report('unhandledrejection', e.reason));

const $ = (id) => {
  const el = document.getElementById(id);
  // A missing element is a real bug — usually index.html and app.js out of step
  // — and it used to take the whole rest of the file down with it, because
  // `null.addEventListener` throws at module scope.
  if (!el) report('missing element', new Error(`#${id} is not in the page`));
  return el;
};
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/** Attach a listener without letting one missing element kill the script. */
function on(id, event, fn) {
  const el = $(id);
  if (el) el.addEventListener(event, fn);
}

const BUSY = ['uploading','preparing','queued','transcribing','queued_render','rendering',
              'combining','editing'];
const LABEL = { uploading:'uploading', preparing:'preparing', queued:'queued',
  transcribing:'transcribing', queued_render:'waiting', rendering:'rendering',
  combining:'joining clips', editing:'cutting', done:'ready', failed:'failed' };
const GEN_LABEL = { queued:'queued', submitting:'starting', generating:'generating',
  downloading:'downloading', done:'done', failed:'failed', cancelled:'cancelled' };
const GEN_BUSY = ['queued','submitting','generating','downloading'];
const FILTERS = [['','All'],['busy','Working'],['ready','Ready'],['done','Done'],['failed','Failed']];
const SORTS = [['new','Newest'],['old','Oldest'],['name','Filename'],
               ['big','Largest'],['small','Smallest'],['slow','Slowest render']];
const PER_PAGE = 24;
const MAC = /Mac|iPhone|iPad/.test(navigator.platform || '');

let me = null, ws = null, wsName = '', spaces = [], tab = 'rlib', libTab = 'photos';
let models = [], model = null, google = null;
let filter = '', page = 0, stats = {}, timer = null, uploading = false;
let texts = [], refPhoto = null, genBusy = false;
let query = '', sort = 'new', picked = new Set(), lastRow = null, jobsOnPage = [];
// Batch state. Declared up here with everything else rather than beside the
// batch code, because paintGoSum() and syncGo() are defined above it and would
// otherwise read genMode while it is still in the temporal dead zone.
let genMode = 'single', pairSrc = 'auto', plan = null, planTimer = null, batchBusy = false;
// Both lists in Create are paged: a workspace accumulates batches, and each one
// leaves a row per pair behind it, so the composer would otherwise sit on top of
// an ever-growing scroll.
const BATCH_PER = 5, GEN_PER = 12;   // 12: two full rows of the 6-across feed grid
let batchPage = 0, genPage = 0;
// Long reels — up here for the same reason: syncGo() and paintGoSum() read them.
const LR_PER = 5;
let lrSegs = [], lrPhoto = null, lrBusy = false, lrPage = 0, lrAiEst = 0.01, lrDurPicked = false,
    lrMaxPicked = false;
let lrLimits = { min_parts: 2, max_parts: 30, max_seconds: 280, max_chars: 400 };
const lrState = { editor: 'rules', zoom: true, shorten_pauses: true, captions: true };
const lrcState = { editor: 'rules', zoom: true, shorten_pauses: true, captions: true };
let lrcClips = [], lrPaint = null, lrcPaint = null;

const esc = (s) => { const d = document.createElement('div'); d.textContent = s ?? ''; return d.innerHTML; };
const escAttr = (s) => esc(s).replace(/"/g, '&quot;');
const REDUCED = matchMedia('(prefers-reduced-motion: reduce)');
/** A real pointer that can hover: hover-to-play means nothing on a touch screen. */
const HOVER = matchMedia('(hover: hover) and (pointer: fine)');
const fmtBytes = (n) => !n ? '0 B'
  : n < 1048576 ? (n/1024).toFixed(0)+' KB'
  : n < 1073741824 ? (n/1048576).toFixed(1)+' MB' : (n/1073741824).toFixed(2)+' GB';
const fmtDur = (s) => { if (!s) return ''; const m=Math.floor(s/60), r=Math.round(s%60);
                        return m ? `${m}m ${r}s` : `${r}s`; };
const usd = (n) => '$' + Number(n || 0).toFixed(2);
const q = (extra = {}) => {
  const p = new URLSearchParams({ workspace_id: ws || '' });
  for (const [k, v] of Object.entries(extra)) if (v !== '' && v != null) p.set(k, v);
  return p.toString();
};

async function api(url, method, body) {
  const r = await fetch(url, {
    method: method || 'GET',
    headers: body ? {'Content-Type':'application/json'} : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (r.status === 401) { location.href = 'login'; throw new Error('signed out'); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    const detail = d.detail;
    const e = new Error(typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map(x => x.reason || x).join('; ')
      : (detail?.error || r.statusText));
    e.hint = (detail && typeof detail === 'object' && !Array.isArray(detail)) ? (detail.hint || '') : '';
    throw e;
  }
  return d;
}

/* ═══════════════════ toasts / dialogs / modals (ui.js) ══════════════════ */

const { toast, ask, openModal, closeModal, topModal, ic, hydrate } = window.UI;
const modalStack = window.UI.stack;
const oops = (e) => toast(e.message || String(e), { body: e.hint || '', kind: 'bad' });
const cap1 = (s) => s ? s[0].toUpperCase() + s.slice(1) : '';
const initial = (s) => (String(s || '').trim()[0] || '·').toUpperCase();
/** "3 min ago" from a unix time in seconds. */
function ago(ts) {
  if (!ts) return '';
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  const d = Math.floor(s / 86400);
  return d === 1 ? 'yesterday' : `${d} days ago`;
}
/** Only touch the DOM when the markup really changed. The lists in Create and
    Results are redrawn by the poll every few seconds, and rewriting identical
    markup restarts every hover video and drops keyboard focus each time. */
const lastHtml = new WeakMap();
function setHtml(el, html) {
  if (!el || lastHtml.get(el) === html) return false;
  el.innerHTML = html;
  lastHtml.set(el, html);
  return true;
}
/** A status chip: never colour alone, always an icon and a word. */
const KIND_ICON = { ready: 'check_circle', failed: 'x_circle', attn: 'alert', off: 'ban',
                    working: 'loader', queued: 'clock', neutral: 'circle', beta: 'flask' };
function chip(kind, label, sm) {
  return `<span class="chip${sm ? ' sm' : ''} k-${kind}">${ic(KIND_ICON[kind] || 'circle', sm ? 12 : 13,
    kind === 'working' ? 'spin' : '')}${esc(label)}</span>`;
}

function closeTop() {
  const id = topModal();
  if (!id) return false;
  if (id === 'dlg') return false;        // ui.js owns Escape for the dialog
  // The first-login password change cannot be waved away: there is no way
  // round it but choosing a password.
  if (id === 'pwModal' && forced) return true;
  if (id === 'modal') { closePreview(); return true; }
  // Async on purpose: it may stop to ask whether to throw the edits away, and
  // the editor stays open until that is answered.
  if (id === 'capModal') { closeCapEditor(); return true; }
  closeModal(id);
  return true;
}
// Click the backdrop to dismiss — but never the forced password change.
for (const id of ['modal','capModal','cmpModal','wsTplModal','pickModal','palette','keysModal','lrModal','styleModal',
                  'wsSheet','navSheet']) {
  $(id).addEventListener('click', (e) => { if (e.target === $(id)) closeTop(); });
}
on('capX', 'click', () => closeCapEditor());
on('cmpX', 'click', () => closeModal('cmpModal'));
on('lrcX', 'click', () => closeModal('lrModal'));
on('pickX', 'click', () => { pickHandler = null; closeModal('pickModal'); });
// The modifier key, as this keyboard has it.
if (!MAC) {
  for (const k of $$('kbd.mod')) k.textContent = 'Ctrl';
  for (const k of $$('kbd .mod')) k.textContent = 'Ctrl ';
}

/* ═══════════════════════════════ the sidebar ═════════════════════════════ */

const TAB_NAME = { rlib: ['Reels', 'Library'], create: ['Reels', 'Create'], reels: ['Reels', 'Clips'],
  ipics: ['Images', 'Pictures'], images: ['Images', 'Create & edit'], iresults: ['Images', 'Results'] };

function paintRail() {
  const w = ws ? spaces.find(x => x.id === ws) : null;
  const n = spaces.length;
  $('wswName').textContent = w ? wsName : 'All workspaces';
  $('wswMeta').textContent = w ? `${w.clips} clip${w.clips === 1 ? '' : 's'}`
                               : `${n} workspace${n === 1 ? '' : 's'}`;
  $('wswMark').innerHTML = w ? esc(initial(wsName)) : ic('grid', 15);
  $('mWsName').textContent = w ? wsName : 'Workspaces';
  $('mWsMark').innerHTML = w ? esc(initial(wsName)) : ic('grid', 15);
  for (const a of $$('.side [data-t], #navSheet [data-t]')) {
    const here = !!ws && a.dataset.t === tab;
    a.classList.toggle('on', here);
    if (here) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  $('nReels').textContent = ws && stats.total ? stats.total : '';
  $('nCreate').textContent = '';
  $('nLib').textContent = '';
  if (!ws) { $('nPics').textContent = ''; $('nImg').textContent = ''; }
  $('shRename').hidden = !ws;
  paintMobileFab();
}

/** On a phone the floating button does the one thing the screen is for:
    Create reels everywhere, and on Clips, taking home what is new. */
function paintMobileFab() {
  const f = $('mFab');
  const fresh = ws && tab === 'reels' ? (stats.pending_download || 0) : 0;
  f.dataset.zip = fresh ? '1' : '';
  setHtml(f, fresh ? `${ic('download', 18)}Download ${fresh} new` : `${ic('sparkles', 18)}Create reels`);
  f.hidden = (!!ws && tab === 'create') || !spaces.length;
}

function paintTitle() {
  const acts = $('topActs');
  if (!ws) {
    $('crumbA').hidden = true; $('crumbSep').hidden = true;
    $('ttl').textContent = 'Workspaces';
    $('ttlSub').hidden = true;
    acts.innerHTML =
      `<button class="btn btn-gh btn-sm" type="button" data-top="cmd">${ic('command', 14)}Commands`
      + `<kbd>${MAC ? '⌘' : 'Ctrl'} K</kbd></button>`
      + `<button class="btn btn-pri btn-sm" type="button" data-top="new">${ic('plus', 14)}New workspace</button>`;
    document.title = 'Workspaces · captions';
    return;
  }
  const [a, b] = TAB_NAME[tab] || ['', 'Workspace'];
  $('crumbA').textContent = a;
  $('crumbA').hidden = false; $('crumbSep').hidden = false;
  $('ttl').textContent = b;
  $('ttlSub').textContent = wsName; $('ttlSub').hidden = false;
  acts.innerHTML = `<button class="btn btn-gh btn-sm" type="button" data-top="rename">${ic('pencil', 14)}Rename workspace</button>`;
  document.title = `${b} · ${wsName} · captions`;
}
on('topActs', 'click', (e) => {
  const b = e.target.closest('[data-top]'); if (!b) return;
  ({ cmd: openPalette, new: newWorkspace, rename: renameCurrent })[b.dataset.top]();
});

/** The workspace list, for the sidebar's pop-over and the phone's sheet. */
function wsMenuHtml(item) {
  return spaces.map(w => {
    const here = w.id === ws;
    return `<button class="${item}${here ? ' on' : ''}" type="button" role="menuitemradio"
        aria-checked="${here}" data-go="${escAttr(w.id)}">
      <span class="ws-sw" aria-hidden="true">${esc(initial(w.name))}</span>
      <span class="trunc">${esc(w.name)}</span><small class="num">${w.clips}</small>
      ${here ? ic('check', 14, 'ck') : ''}</button>`;
  }).join('')
  + (spaces.length ? '<div class="pop-sep"></div>' : '')
  + `<button class="${item}" type="button" role="menuitem" data-all="1">${ic('grid')}All workspaces<kbd>G W</kbd></button>`
  + `<button class="${item}" type="button" role="menuitem" data-new="1">${ic('plus')}New workspace<kbd>N</kbd></button>`;
}
function wsMenuClick(e, close) {
  const go = e.target.closest('[data-go]'), nw = e.target.closest('[data-new]'),
        all = e.target.closest('[data-all]');
  if (!go && !nw && !all) return;
  close();
  if (go) openWorkspace(go.dataset.go);
  else if (nw) newWorkspace();
  else showWorkspaces();
}

$('wswBtn').addEventListener('click', (e) => {
  e.stopPropagation();
  const open = $('wsw').classList.contains('open');
  closeMenus();
  if (open) return;
  $('wswPop').innerHTML = `<div class="pop-hd">Switch workspace</div>` + wsMenuHtml('pop-i');
  openMenu('wsw');
  $('wswPop').querySelector('.pop-i')?.focus();
});
$('wswPop').addEventListener('click', (e) => wsMenuClick(e, closeMenus));

/** The sidebar's links work from anywhere: outside a workspace they open the
    one used last, at that page. */
function lastWorkspace() {
  let id = null;
  try { id = localStorage.getItem('captions.lastws'); } catch { /* private mode */ }
  if (id && spaces.some(w => w.id === id)) return id;
  const best = [...spaces].sort((a, b) => (b.last_at || 0) - (a.last_at || 0))[0];
  return best ? best.id : null;
}
function goTab(t) {
  if (ws) return setTab(t);
  const id = lastWorkspace();
  if (!id) return newWorkspace();
  tab = t;
  openWorkspace(id);
}
for (const el of [$('nav'), $('nav2'), $('ctaCreate')]) {
  el.addEventListener('click', (e) => {
    const a = e.target.closest('[data-t]'); if (a) goTab(a.dataset.t);
  });
}
on('mFab', 'click', () => {
  // Same links as the toolbar, clicked from here so the download keeps the
  // user's gesture and the same questions get asked.
  if ($('mFab').dataset.zip) ($('zipNew').hidden ? $('zip') : $('zipNew')).click();
  else goTab('create');
});

/* ---- the phone: a workspace pill and a menu, both as bottom sheets ---- */
on('mWs', 'click', () => {
  $('wsSheetList').innerHTML = wsMenuHtml('pop-i');
  openModal('wsSheet');
});
on('wsSheetList', 'click', (e) => wsMenuClick(e, () => closeModal('wsSheet')));
on('mMenu', 'click', () => openModal('navSheet'));
on('mSearch', 'click', () => openPalette());
on('navSheet', 'click', (e) => {
  const t = e.target.closest('[data-t]'), s = e.target.closest('[data-sh]');
  if (!t && !s) return;
  closeModal('navSheet');
  if (t) return goTab(t.dataset.t);
  ({ search: openPalette, rename: renameCurrent, pw: () => openPasswordModal(false),
     out: signOut })[s.dataset.sh]();
});

/* ═══════════════════════════════ workspaces ══════════════════════════════ */

async function loadWorkspaces() { spaces = (await api('api/workspaces')).workspaces; }

/* A strip of the newest posters on each card. Fetched once per workspace and
   again only when its newest clip changes, so the poll costs nothing extra. */
const wsPosters = new Map();
async function fetchWsPosters(w) {
  const key = String(w.last_at || 0) + ':' + w.clips;
  const have = wsPosters.get(w.id);
  if (have && have.key === key) return false;
  wsPosters.set(w.id, { key, ids: have ? have.ids : [] });
  if (!w.clips) { wsPosters.set(w.id, { key, ids: [] }); return true; }
  try {
    const d = await api('api/jobs?' + new URLSearchParams({ workspace_id: w.id, limit: 8, sort: 'new' }));
    const ids = (d.jobs || []).filter(j => j.has_poster).slice(0, 3).map(j => j.id);
    wsPosters.set(w.id, { key, ids });
    return true;
  } catch { return false; }
}
async function loadWsPosters() {
  const changed = await Promise.all(spaces.map(fetchWsPosters));
  if (changed.some(Boolean) && !ws) drawWorkspaces();
}

function drawWorkspaces() {
  $('firstRun').hidden = spaces.length > 0;
  $('wsGrid').hidden = !spaces.length;
  if (!spaces.length) { $('wsGrid').innerHTML = ''; return; }
  setHtml($('wsGrid'), spaces.map(w => {
    const ids = (wsPosters.get(w.id) || {}).ids || [];
    const strip = ids.length
      ? ids.map(id => `<span class="wc-th"><img src="api/jobs/${escAttr(id)}/poster" alt="" loading="lazy"></span>`).join('')
      : `<span class="wc-empty">${w.clips ? 'No posters yet' : 'No clips yet'}</span>`;
    const tags = [
      w.busy ? chip('working', `${w.busy} working`, true) : '',
      w.ready ? chip('ready', `${w.ready} ready`, true) : '',
      w.failed ? chip('failed', `${w.failed} failed`, true) : '',
    ].join('');
    const meta = `${w.clips} clip${w.clips === 1 ? '' : 's'}${w.last_at ? ' · ' + ago(w.last_at) : ''}`;
    return `<article class="wc" data-ws="${escAttr(w.id)}">
      <a class="wc-strip" href="#" data-open="${escAttr(w.id)}" tabindex="-1" aria-hidden="true">${strip}</a>
      <div class="wc-b">
        <span class="ws-sw" aria-hidden="true">${esc(initial(w.name))}</span>
        <div class="grow"><a class="wc-n" href="#" data-open="${escAttr(w.id)}">${esc(w.name)}</a>
          <span class="wc-m num">${esc(meta)}</span></div>
        <div class="wc-act">
          <button class="ib sm" type="button" data-act="rename" data-id="${escAttr(w.id)}"
                  aria-label="Rename ${escAttr(w.name)}" title="Rename">${ic('pencil', 15)}</button>
          <button class="ib sm bad" type="button" data-act="delete" data-id="${escAttr(w.id)}"
                  aria-label="Delete ${escAttr(w.name)}" title="Delete">${ic('trash', 15)}</button>
        </div>
      </div>
      <div class="wc-tags">${tags}</div>
    </article>`;
  }).join('') +
    `<button class="wc wc-new" type="button" data-act="new">${ic('plus', 18)}<b>New workspace</b></button>`);
}

async function createWorkspace(name) {
  const r = await api('api/workspaces', 'POST', { name: name.trim() });
  await loadWorkspaces();
  drawWorkspaces(); paintTitle();
  toast(`“${name.trim()}” created`, { kind: 'ok' });
  tab = 'create';
  openWorkspace(r.id);
}

async function newWorkspace() {
  const name = await ask({ title: 'New workspace', value: '',
    placeholder: 'A client, a batch, a month…',
    why: 'Only you can see it. Nothing is created for you until you name it.',
    yes: 'Create' });
  if (!name || !name.trim()) return;
  try { await createWorkspace(name); } catch (e) { oops(e); }
}
on('firstForm', 'submit', async (e) => {
  e.preventDefault();
  const name = $('firstName').value;
  if (!name.trim()) { $('firstName').focus(); return; }
  $('firstGo').disabled = true;
  try { await createWorkspace(name); $('firstName').value = ''; }
  catch (ex) { oops(ex); }
  finally { $('firstGo').disabled = false; }
});

async function renameCurrent() {
  const w = spaces.find(x => x.id === ws); if (!w) return;
  await renameWorkspace(w);
}
async function renameWorkspace(w) {
  const name = await ask({ title: 'Rename workspace', value: w.name, yes: 'Rename' });
  if (name === null || !name.trim() || name === w.name) return;
  try {
    await api(`api/workspaces/${w.id}`, 'PATCH', { name: name.trim() });
    await loadWorkspaces();
    if (ws === w.id) wsName = name.trim();
    drawWorkspaces(); paintRail(); paintTitle();
    $('dropWs').textContent = wsName;
  } catch (e) { oops(e); }
}

async function deleteWorkspace(w) {
  const ok = await ask({
    title: `Delete “${w.name}”?`, danger: true, yes: 'Delete it',
    why: `${w.clips} clip${w.clips === 1 ? '' : 's'}, plus every photo and text in it, `
       + 'are deleted from the server. This cannot be undone.' });
  if (!ok) return;
  try {
    const r = await api(`api/workspaces/${w.id}`, 'DELETE');
    if (ws === w.id) { ws = null; }
    await loadWorkspaces();
    showWorkspaces();
    toast(`“${w.name}” deleted`, { body: `${r.clips_removed} clip(s) removed`, kind: 'ok' });
  } catch (e) { oops(e); }
}

$('wsGrid').addEventListener('click', async (e) => {
  const act = e.target.closest('[data-act]');
  if (act) {
    e.stopPropagation();
    if (act.dataset.act === 'new') return newWorkspace();
    const w = spaces.find(x => x.id === act.dataset.id); if (!w) return;
    if (act.dataset.act === 'rename') return renameWorkspace(w);
    if (act.dataset.act === 'delete') return deleteWorkspace(w);
    return;
  }
  const card = e.target.closest('[data-open]') || e.target.closest('.wc[data-ws]');
  if (!card) return;
  e.preventDefault();
  openWorkspace(card.dataset.open || card.dataset.ws);
});

function showWorkspaces() {
  ws = null; filter = ''; page = 0; query = ''; picked.clear();
  $('viewWorkspace').hidden = true; $('viewWs').hidden = false;
  drawWorkspaces(); paintRail(); paintTitle(); schedule();
  loadWsPosters();
}

function openWorkspace(id) {
  const w = spaces.find(x => x.id === id);
  if (!w) return showWorkspaces();
  try { localStorage.setItem('captions.lastws', id); } catch { /* private mode */ }
  ws = id; wsName = w.name; filter = ''; page = 0; query = '';
  // Every per-workspace list starts at the top again, and the template belongs
  // to the workspace now, so none of it may carry over from the last one.
  batchPage = 0; genPage = 0; tplInfo = null;
  LIB.images.page = 0; LIB.voiceovers.page = 0;
  LIB.images.picked.clear(); LIB.voiceovers.picked.clear();
  picked.clear(); $('q').value = ''; $('qClr').hidden = true; $('qKbd').hidden = false;
  $('dropWs').textContent = w.name;
  paintStyleBtns();
  $('viewWs').hidden = true; $('viewWorkspace').hidden = false;
  $('list').innerHTML = '';
  for (const id of ['gens', 'lrList', 'batches', 'imgList']) { $(id).innerHTML = ''; lastHtml.delete($(id)); }
  stats = {};
  setTab(tab);
  window.scrollTo(0, 0);
}

/* ══════════════════════════════ section shell ════════════════════════════ */

function setTab(t) {
  if (!TAB_NAME[t]) t = 'create';
  tab = t;
  $('tabLibrary').hidden   = t !== 'rlib';
  $('tabCreate').hidden    = t !== 'create';
  $('tabReels').hidden     = t !== 'reels';
  $('tabPics').hidden      = t !== 'ipics';
  $('tabImages').hidden    = t !== 'images';
  $('tabIResults').hidden  = t !== 'iresults';
  paintRail(); paintTitle();
  if (t === 'create')  { refreshGoogle(); refreshGenerations(); refreshBatches();
                         refreshLongReels(); refreshTemplate(); refreshPlan(); }
  if (t === 'images')   { refreshGoogle(); loadImageModels(); paintImgSource();
                          refreshImages(); }
  if (t === 'iresults') { refreshImages(); }
  if (t === 'ipics')    { libTab = 'photos'; loadLibrary(); }
  if (t === 'rlib')     { loadLibrary(); }
  if (t === 'reels')   { refreshClips(); }
  schedule();
}

/* ════════════════════════════════ create ════════════════════════════════ */

async function loadModels() {
  if (models.length) return;
  // Video only. The catalogue holds both kinds, and an image model in the
  // reels picker is not merely useless — it cannot make a clip at all.
  try { models = (await api('api/models')).models.filter(m => m.kind !== 'image'); }
  catch { return; }
  if (!models.length) return;
  const cheapest = Math.min(...models.map(x => x.usd_per_second));
  model = models.find(m => m.usd_per_second === cheapest) || models[0];
  drawModels();
}

/** What a model can do, as chips: an icon and a word each. */
function capsHtml(m) {
  const c = [];
  c.push(m.audio ? `<span class="chip sm k-ready">${ic('volume', 12)}Audio</span>`
                 : `<span class="chip sm k-off">${ic('ban', 12)}Silent</span>`);
  if (m.supports_image) c.push(`<span class="chip sm k-neutral">${ic('image', 12)}Photo → video</span>`);
  c.push(`<span class="chip sm k-neutral">${esc(m.resolutions.length ? m.resolutions.join(' / ') : 'Model decides')}</span>`);
  if (/preview/.test(m.id)) c.push(`<span class="chip sm k-beta">${ic('flask', 12)}Preview</span>`);
  return c.join('');
}
/** The list price, as the catalogue gives it. Never a total, never an estimate. */
function listPrice(m) {
  const base = `${usd(m.usd_per_second)}<small>/s</small>`;
  return m.audio_surcharge
    ? `${base}<small style="display:block;margin-top:4px">${usd(m.usd_per_second + m.audio_surcharge)}/s with audio</small>`
    : base;
}

function drawModels() {
  if (!models.length) {
    $('modelBtn').innerHTML = '<span class="mb-t"><span class="nm">No models available</span></span>';
    $('modelBtn').disabled = true;
    $('modelCards').innerHTML =
      '<div class="empty flat"><b>No models available</b>'
      + 'The catalogue in <code>app/models.json</code> is empty or every entry is disabled.</div>';
    return;
  }
  $('modelBtn').disabled = false;
  $('modelBtn').innerHTML = `<span class="mb-t">
      <span class="mb-l"><span class="nm">${esc(model.label)}</span>
        <span class="pr num">${usd(model.usd_per_second)}/s</span></span>
      <span class="caps">${capsHtml(model)}</span></span>
    <span class="mut">${ic('chevron_down', 18)}</span>`;
  $('modelCards').innerHTML = models.map(m => {
    const on = model && m.id === model.id;
    return `<button class="mcard${on ? ' on' : ''}" type="button" role="option" aria-selected="${on}"
        data-m="${escAttr(m.id)}">
      <span class="rad">${ic('check', 12)}</span>
      <span class="mc-b"><b>${esc(m.label)}</b><p>${esc(m.blurb || '')}</p>
        <span class="caps">${capsHtml(m)}</span></span>
      <span class="pr num">${listPrice(m)}</span></button>`;
  }).join('');
  syncOptions();
}
$('modelBtn').addEventListener('click', (e) => {
  e.stopPropagation();
  const open = $('modelMenu').classList.contains('open');
  closeMenus();
  if (open) return;
  openMenu('modelMenu');
  ($('modelCards').querySelector('.mcard.on') || $('modelCards').querySelector('.mcard'))?.focus();
});
$('modelCards').addEventListener('click', (e) => {
  const c = e.target.closest('[data-m]'); if (!c) return;
  model = models.find(m => m.id === c.dataset.m);
  closeMenus();
  drawModels();
  $('modelBtn').focus();
});

/* Length, resolution and shape: the <select> stays the source of truth — every
   reader of the value reads it — and a row of buttons mirrors it whenever the
   choice is short enough to show at once. */
const SEG_UNIT = { dur: 's' };
function mirrorSeg(sel) {
  const seg = $(sel.id + 'Seg');
  const opts = [...sel.options];
  const useSeg = opts.length >= 1 && opts.length <= 5;
  seg.hidden = !useSeg; sel.hidden = useSeg;
  if (!useSeg) return;
  seg.innerHTML = opts.map(o => {
    const on = o.value === sel.value;
    return `<button type="button" role="radio" aria-checked="${on}" class="${on ? 'on' : ''}"
      data-v="${escAttr(o.value)}">${esc(o.textContent)}${SEG_UNIT[sel.id] || ''}</button>`;
  }).join('');
}
function mirrorOpts() { for (const id of ['dur', 'res', 'asp']) mirrorSeg($(id)); }
for (const id of ['dur', 'res', 'asp']) {
  $(id + 'Seg').addEventListener('click', (e) => {
    const b = e.target.closest('[data-v]'); if (!b) return;
    $(id).value = b.dataset.v;
    $(id).dispatchEvent(new Event('change'));
    mirrorSeg($(id));
    $(id + 'Seg').querySelector(`[data-v="${CSS.escape(b.dataset.v)}"]`)?.focus();
  });
}

function syncOptions() {
  if (!model) return;
  const fill = (el, values, keep) => {
    el.innerHTML = values.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    if (keep && values.includes(keep)) el.value = keep;
  };
  // Per select, not all-or-nothing. Models differ in *which* choices they
  // offer: Omni Flash takes a length and a shape but picks its own resolution.
  // Hiding all three because one was missing is what left this composer with
  // nothing to set at all.
  fill($('dur'), model.durations.map(String), $('dur').value);
  fill($('res'), model.resolutions, $('res').value);
  fill($('asp'), model.aspect_ratios, $('asp').value || '9:16');
  // A long reel wants the longest clips the model makes: fewer joins, and the
  // characters-per-clip default assumes ten seconds. Until somebody picks one.
  if (genMode === 'long' && !lrDurPicked && model.durations.length)
    $('dur').value = String(model.durations[model.durations.length - 1]);
  if (genMode === 'long' && lrPaint) followDur();
  $('optDur').hidden = !model.durations.length;
  $('optRes').hidden = !model.resolutions.length;
  $('optAsp').hidden = !model.aspect_ratios.length;
  // A long reel is cut at 720x1280; the server makes its clips 9:16 at 720p.
  if (genMode === 'long') { $('optRes').hidden = true; $('optAsp').hidden = true; }

  const missing = [
    !model.durations.length && 'length',
    !model.resolutions.length && 'resolution',
    !model.aspect_ratios.length && 'shape',
  ].filter(Boolean);
  $('opts').hidden = missing.length === 3;
  $('fixedNote').hidden = !missing.length;
  if (missing.length) {
    const list = missing.length === 1 ? missing[0]
      : missing.slice(0, -1).join(', ') + ' and ' + missing[missing.length - 1];
    $('fixedNote').textContent =
      `${model.label} chooses its own ${list} — there is nothing to set for `
      + `${missing.length === 1 ? 'that' : 'those'}.`;
  }

  $('audio').disabled = !model.audio;
  if (!model.audio) { $('audio').checked = false; $('autocap').checked = false; }
  if (!model.supports_image && refPhoto) clearRef();
  $('pickPhoto').disabled = !model.supports_image;
  mirrorOpts();
  paintGoSum();
}

/** The clip length the composer is set to, or the model's own when it fixes it. */
function clipSecs() {
  if (!model) return 0;
  return Number($('dur').value) || model.durations[model.durations.length - 1] || model.max_seconds || 8;
}

/** What the button will make, in clips and seconds. Deliberately no money: the
    model's list price is on its card, and that is the only figure shown. */
function paintGoSum() {
  if (!model) { $('goSum').textContent = '—'; $('goNote').textContent = ''; return; }
  const secs = clipSecs();
  const shape = [Number($('dur').value) ? `${secs}s` : 'length set by the model',
                 $('res').value, $('asp').value].filter(Boolean).join(' · ');
  if (genMode === 'long') {
    const n = lrLines().length;
    $('goSum').textContent = n ? `${n} clip${n === 1 ? '' : 's'}` : 'No lines yet';
    $('goNote').textContent = n ? `one long reel · about ${fmtDur(n * lrDur())} before cuts`
                                : 'Split a script into lines first';
    return;
  }
  if (genMode === 'batch') {
    const n = plan ? plan.count : 0;
    $('goSum').textContent = `${n} clip${n === 1 ? '' : 's'}`;
    $('goNote').textContent = n ? `one per pair · ${shape}` : 'Nothing to pair yet';
    return;
  }
  $('goSum').textContent = '1 clip';
  $('goNote').textContent = shape;
}
['dur','res','asp'].forEach(id => $(id).addEventListener('change', () => {
  mirrorSeg($(id));
  paintGoSum(); if (genMode === 'batch') refreshPlan();
  if (genMode === 'long') { if (id === 'dur') lrDurPicked = true; paintSegSum(); followDur(); }
}));
$('audio').addEventListener('change', () => {
  paintGoSum();
  if (!$('audio').checked && $('autocap').checked) {
    $('autocap').checked = false;
    toast('Auto-captioning turned off too', {
      body: 'There is no speech to transcribe without audio. Tick it again if you meant to.' });
  }
});

async function refreshGoogle() {
  try {
    google = await api('api/google');
    // The models and their prices stay browsable either way — you want to see
    // what a reel costs *before* going off to set up billing. Only the button
    // that actually spends money is gated.
    $('needsGoogle').hidden = !!google.linked;
    await loadModels();
    syncGo();
    if (lrPaint) lrPaint();
  } catch { /* transient; the poller comes back */ }
}
/** The button, and in words why it is off when it is — a tooltip alone is
    invisible on a phone and to a screen reader. */
function setGoWhy(why) {
  $('go').title = why;
  $('goWhy').hidden = !why;
  $('goWhy').innerHTML = why ? `${ic('info', 14)}<span>${esc(why)}</span>` : '';
}
function syncGo() {
  const linked = !!(google && google.linked) && !!model;
  if (genMode === 'long') {
    const why = model ? longBlocker(linked) : 'Loading models…', n = lrLines().length;
    $('go').disabled = !!why;
    setGoWhy(why);
    $('go').innerHTML = `${ic('sparkles')}Generate long reel${n ? ` · ${n} clips` : ''}`;
    return;
  }
  const pairs = genMode === 'batch' ? (plan ? plan.count : 0) : 1;
  const ready = linked && pairs > 0;
  $('go').disabled = !ready;
  setGoWhy(!linked ? (model ? 'Link a Google Cloud account first' : '')
           : !pairs ? 'Nothing to pair yet' : '');
  $('go').innerHTML = genMode === 'batch'
    ? `${ic('sparkles')}Start batch${pairs ? ` · ${pairs}` : ''}`
    : `${ic('sparkles')}Generate<kbd>${MAC ? '⌘' : 'Ctrl'} ↵</kbd>`;
}

function paintRef() {
  $('refThumb').hidden = !refPhoto;
  if (refPhoto) $('refThumb').src = `api/library/photos/${refPhoto.id}/file`;
  $('clearPhoto').hidden = !refPhoto;
  $('refLabel').textContent = refPhoto ? refPhoto.filename : 'No reference photo';
}
function clearRef() {
  refPhoto = null;
  paintRef();
}
$('clearPhoto').addEventListener('click', clearRef);

$('pickPhoto').addEventListener('click', () => choosePhoto('Choose a reference photo', (p) => {
  refPhoto = p;
  paintRef();
}, 'It becomes the first frame of the clip. Newest first.'));

/** A library item's status, as a chip. */
function libChip(st, sm = true) {
  st = st || 'unused';
  return st === 'used' ? chip('ready', 'Used', sm) : st === 'failed' ? chip('failed', 'Failed', sm)
                       : chip('neutral', cap1(st), sm);
}

$('fromTexts').addEventListener('click', async () => {
  try { await loadTexts(); } catch (e) { return oops(e); }
  if (!texts.length) {
    toast('No voice-overs yet', { body: 'Add some under Library → Voice-overs.' });
    return;
  }
  openPicker('Use a voice-over',
    `<div class="texts">${texts.map(t => `
       <button class="text" type="button" data-t="${escAttr(t.id)}">
         <span class="b">${esc(t.body)}</span>${libChip(t.status)}</button>`).join('')}</div>`,
    (el) => {
      const c = el.closest('[data-t]'); if (!c) return false;
      $('prompt').value = texts.find(t => t.id === c.dataset.t).body;
      $('prompt').focus();
      return true;
    }, 'It replaces what is in the prompt box.');
});

$('saveText').addEventListener('click', async () => {
  const body = $('prompt').value.trim();
  if (!body) { toast('Nothing to save', { body: 'Write the line first.' }); return; }
  try {
    // No title any more — a voice-over is the spoken text and its status.
    await api('api/library/voiceovers', 'POST', { workspace_id: ws, body });
    texts = [];
    if (tab === 'library' && libTab === 'texts') loadLibrary();
    toast('Saved as a voice-over', { kind: 'ok' });
  } catch (e) { oops(e); }
});

async function generate() {
  if ($('go').disabled) return;
  $('genErr').textContent = '';
  const promptText = $('prompt').value.trim();
  if (!promptText) {
    $('genErr').textContent = 'Describe the reel first.';
    $('prompt').focus();
    return;
  }
  if (!model) { $('genErr').textContent = 'Pick a model first.'; return; }
  $('go').disabled = true; $('go').textContent = 'Starting…';
  try {
    await api('api/generations', 'POST', {
      workspace_id: ws, model_id: model.id, prompt: promptText,
      duration_seconds: Number($('dur').value),
      resolution: $('res').value, aspect_ratio: $('asp').value,
      generate_audio: $('audio').checked, auto_caption: $('autocap').checked,
      asset_id: refPhoto ? refPhoto.id : null,
    });
    toast('Generation queued', { body: `${model.label}. It shows up in the live feed.`, kind: 'work' });
    genPage = 0;
    refreshGenerations();
  } catch (e) {
    $('genErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { syncGo(); }
}
$('go').addEventListener('click', () => (genMode === 'batch' ? startBatch()
  : genMode === 'long' ? startLongReel() : generate()));
$('prompt').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); generate(); }
});

/* ═══════════════════════════ batch generation ═══════════════════════════ */
/*
   Pairs an image with a voice-over, in order, and queues the lot. The prompt
   comes from the template in Settings with {{Voice-over}} swapped for the line —
   so a batch of forty differs in exactly one respect, which is the point.

   Everything after the button is the server's: the queue, the per-user cap and
   the retries all live there, so closing this tab does not stop a run. What the
   page does is poll and show progress.
*/

/** Mark one button of a .seg as the current one, with the ARIA state its role wants. */
function segOn(el, attr, value) {
  for (const b of el.querySelectorAll(`[data-${attr}]`)) {
    const on = b.dataset[attr] === value;
    b.classList.toggle('on', on);
    const role = b.getAttribute('role');
    if (role === 'tab') b.setAttribute('aria-selected', String(on));
    else if (role === 'radio') b.setAttribute('aria-checked', String(on));
  }
}

function setGenMode(m) {
  genMode = m;
  segOn($('genModes'), 'g', m);
  $('modeSingle').hidden = m !== 'single';
  $('modeBatch').hidden = m !== 'batch';
  $('modeLong').hidden = m !== 'long';
  $('genToggles').hidden = m === 'long';
  syncOptions();
  if (m === 'batch') { refreshTemplate(); refreshPlan(); }
  else if (m === 'long') { refreshTemplate(); restoreLongDraft(); paintGoSum(); syncGo(); }
  else { paintGoSum(); syncGo(); }
}
$('genModes').addEventListener('click', (e) => {
  const b = e.target.closest('[data-g]'); if (b) setGenMode(b.dataset.g);
});
$('pairSrc').addEventListener('click', (e) => {
  const b = e.target.closest('[data-src]'); if (!b) return;
  pairSrc = b.dataset.src;
  segOn($('pairSrc'), 'src', pairSrc);
  refreshPlan();
});

function batchBody() {
  const body = {
    workspace_id: ws,
    model_id: model ? model.id : '',
    duration_seconds: Number($('dur').value) || undefined,
    resolution: $('res').value, aspect_ratio: $('asp').value,
    generate_audio: $('audio').checked, auto_caption: $('autocap').checked,
  };
  if (pairSrc === 'selected') {
    // Only in this mode: sending empty arrays in auto mode would read as
    // "pair nothing" rather than "pair everything unused".
    body.image_ids = [...LIB.images.picked];
    body.voice_ids = [...LIB.voiceovers.picked];
  }
  return body;
}

/** Ask the server what a batch would do. Debounced — ticking twenty images
    should cost one round trip, not twenty. */
function refreshPlan() {
  if (genMode !== 'batch' || !ws) { paintGoSum(); syncGo(); return; }
  clearTimeout(planTimer);
  planTimer = setTimeout(async () => {
    try { plan = await api('api/batches/plan', 'POST', batchBody()); }
    catch { plan = null; }          // transient; the next poll picks it up
    paintPlan();
  }, 140);
}

function paintPlan() {
  const p = plan;
  $('pairImages').textContent = p ? p.images_available : '—';
  $('pairVoices').textContent = p ? p.voices_available : '—';
  $('pairCount').textContent = p ? p.count : '—';
  $('cPairs').textContent = p && p.count ? p.count : '';
  $('pairNote').textContent = p
    ? `${p.summary} — the first image with the first voice-over, and so on.`
    : 'Paired in order: the first image with the first voice-over, and so on.';
  paintGoSum(); syncGo();
}

async function startBatch() {
  if ($('go').disabled) return;
  $('genErr').textContent = '';
  const n = plan ? plan.count : 0;
  const ok = await ask({
    title: `Generate ${n} clip${n === 1 ? '' : 's'}?`,
    yes: 'Start batch',
    why: `Each pair is one ${model ? model.label : 'Veo'} call billed to your own project. It runs in `
       + `the background — you can close this tab and it carries on.` });
  if (!ok) return;

  const b = $('go');
  b.disabled = true; b.textContent = 'Queueing…';
  try {
    const r = await api('api/batches', 'POST', batchBody());
    LIB.images.picked.clear(); LIB.voiceovers.picked.clear();
    toast(`${r.count} pair${r.count === 1 ? '' : 's'} queued`, { kind: 'work',
      body: 'Progress is under Batches in the live feed. It keeps running whether or not this tab is open.' });
    batchPage = 0;
    refreshBatches(); refreshGenerations(); refreshPlan();
  } catch (e) {
    $('genErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { b.disabled = false; syncGo(); }
}

/** Shared pager for the short lists in Create and Results: previous, where you
    are, next. Says how many there are when it all fits on one page.
    (It used to share its name with the clips pager further down, which
    silently replaced it — so these lists never showed a pager at all.) */
function drawShortPager(el, page, total, per, attr) {
  const pages = Math.ceil(total / per);
  if (pages <= 1) {
    setHtml(el, total > 1 ? `<span class="pg-t mut num">${total} in total</span>` : '');
    return;
  }
  setHtml(el,
    `<button type="button" data-${attr}="${page - 1}" ${page === 0 ? 'disabled' : ''} aria-label="Previous page">${ic('chevron_left')}</button>`
    + `<span class="pg-t num">Page ${page + 1} of ${pages} · ${total} in total</span>`
    + `<button type="button" data-${attr}="${page + 1}" ${page >= pages - 1 ? 'disabled' : ''} aria-label="Next page">${ic('chevron_right')}</button>`);
}

/* ═══════════════════════════════ long reels ═══════════════════════════════ */
/*
   Several clips cut into one reel, podcast style: one person, one script. Two
   ways in — write a script here and generate every line from one photo, or tick
   finished clips in Clips and combine them. Everything after the button is the
   server's (longreel.py): join, listen, cut, caption. The page shows the steps.
*/

const LR_LABEL = { waiting: 'making clips', needs_attention: 'needs you', queued: 'queued',
  assembling: 'joining clips', transcribing: 'listening', editing: 'cutting',
  captioning: 'captioning', done: 'ready', failed: 'failed', cancelled: 'cancelled' };
const LR_ACTIVE = ['waiting', 'queued', 'assembling', 'transcribing', 'editing', 'captioning'];
const LR_STEPS = ['assembling', 'transcribing', 'editing', 'captioning'];
const LR_EDITOR_NOTE = {
  rules: 'Free. Trims the dead air at both ends of every clip and shortens long pauses, '
       + 'from the timing of every word.',
  gemini: 'Gemini watches and listens to the whole reel. On top of the free cut it drops '
        + 'stumbles and repeats, can leave out a broken clip, and tells you when the voice '
        + 'changes between clips. Billed to your Google project.',
};
const lrOptions = (st) => ({ zoom: st.zoom, shorten_pauses: st.shorten_pauses,
                             captions: st.captions });

/** The editor choice and the three switches. Drawn in two places — under the
    script in Create and in the combine dialog — each from its own state. */
function cutControls(el, st) {
  const paint = () => {
    const g = !!(google && google.linked);
    if (!g && st.editor === 'gemini') st.editor = 'rules';
    const note = LR_EDITOR_NOTE[st.editor]
      + (g ? '' : ' The AI editor needs a linked Google Cloud account.');
    const sw = (k, label, sub) => `<label class="sw"><input type="checkbox" role="switch" data-o="${k}"
        ${st[k] ? 'checked' : ''}><span class="sw-t"></span><span class="sw-l">${label}<small>${sub}</small></span></label>`;
    el.innerHTML = `
      <div class="seg full" role="radiogroup" aria-label="Editor">
        <button type="button" role="radio" data-e="rules" aria-checked="${st.editor === 'rules'}"
          class="${st.editor === 'rules' ? 'on' : ''}">${ic('scissors', 15)}Free editor</button>
        <button type="button" role="radio" data-e="gemini" aria-checked="${st.editor === 'gemini'}"
          class="${st.editor === 'gemini' ? 'on' : ''}"
          ${g ? '' : 'disabled title="Link a Google Cloud account first"'}>${ic('sparkles', 15)}AI editor · Gemini</button>
      </div>
      <p class="hint ico-hint">${ic('info', 14)}<span>${esc(note)}</span></p>
      <div class="swg">
        ${sw('zoom', 'Zoom on cuts', 'Hides the jumps')}
        ${sw('shorten_pauses', 'Shorten long pauses', 'Keeps the pace up')}
        ${sw('captions', 'Caption the reel', 'Burned in at the end')}
      </div>`;
  };
  el.onclick = (e) => {
    const b = e.target.closest('[data-e]');
    if (!b || b.disabled) return;
    st.editor = b.dataset.e;
    paint();
    if (st.onchange) st.onchange();
  };
  el.onchange = (e) => {
    const c = e.target.closest('[data-o]');
    if (!c) return;
    st[c.dataset.o] = c.checked;
    if (st.onchange) st.onchange();
  };
  paint();
  return paint;
}

/* ---- Create → Long reel ---- */

function lrMaxChars() { return Number($('lrMax').value) || 130; }
// About thirteen characters a second is unhurried speech: 130 for a ten-second
// clip. Until somebody picks a length by hand, it follows the clip duration, so
// an eight-second model is not handed lines it can only rush or cut off.
const LR_CHARS_PER_SECOND = 13;
function followDur() {
  if (genMode !== 'long') return;
  const s = lrDur(), want = s * LR_CHARS_PER_SECOND;
  $('lrMaxHint').textContent =
    `characters a clip — about ${Math.round(want / 10) * 10} fit ${s} seconds of unhurried speech`;
  if (lrMaxPicked) return;
  const best = [...$('lrMax').options].map(o => Number(o.value))
    .reduce((a, b) => Math.abs(b - want) < Math.abs(a - want) ? b : a);
  if (Number($('lrMax').value) === best) return;
  $('lrMax').value = String(best);
  if (lrSegs.length && JSON.stringify(lrSegs) === lrSplitSnapshot) splitScript(true);
  else drawSegs();
}
function lrLines() { return lrSegs.map(x => x.trim()).filter(Boolean); }
function lrDur() {
  if (!model) return 10;
  return Number($('dur').value)
      || model.durations[model.durations.length - 1] || model.max_seconds || 8;
}

/** Why the button is off, in words, or '' when it can go. */
function longBlocker(linked) {
  const lines = lrLines(), n = lines.length;
  if (!linked) return 'Link a Google Cloud account first';
  if (!model.supports_image) return `${model.label} cannot start from a photo`;
  if (!model.audio) return `${model.label} makes no sound, and a long reel is speech`;
  if (!lrPhoto) return 'Choose the photo of the person speaking';
  if (n < lrLimits.min_parts) return 'Split a script into at least two clips';
  if (n > lrLimits.max_parts) return `At most ${lrLimits.max_parts} clips in one reel`;
  if (lines.some(x => x.length > lrMaxChars()))
    return 'A line is longer than one clip can say — split it, or allow more characters';
  if (n * lrDur() > lrLimits.max_seconds) return `At most ${lrLimits.max_seconds} seconds in all`;
  return '';
}

// The draft lives in this browser, per workspace: a pasted script is too much
// to lose to a reload.
let lrDraftWs = null, lrSaveTimer = null, lrSplitSnapshot = '';
const lrDraftKey = () => 'captions.longreel.' + ws;
function saveLongDraft() {
  if (!ws || lrDraftWs !== ws) return;
  try {
    localStorage.setItem(lrDraftKey(), JSON.stringify({
      script: $('lrScript').value, segs: lrSegs, max: $('lrMax').value, max_picked: lrMaxPicked,
      photo: lrPhoto, title: $('lrTitle').value, split: lrSplitSnapshot }));
  } catch { /* private mode or full — the draft just does not survive a reload */ }
}
function saveLongDraftSoon() { clearTimeout(lrSaveTimer); lrSaveTimer = setTimeout(saveLongDraft, 400); }

function restoreLongDraft() {
  if (!lrPaint) {
    lrState.onchange = () => { paintGoSum(); syncGo(); };
    lrPaint = cutControls($('lrCut'), lrState);
  }
  if (lrDraftWs === ws) { drawSegs(); followDur(); return; }
  lrDraftWs = ws;
  let d = null;
  try { d = JSON.parse(localStorage.getItem(lrDraftKey()) || 'null'); } catch { d = null; }
  $('lrScript').value = (d && d.script) || '';
  lrSegs = d && Array.isArray(d.segs) ? d.segs.map(String) : [];
  lrSplitSnapshot = (d && d.split) || '';
  if (d && d.max && [...$('lrMax').options].some(o => o.value === String(d.max))) $('lrMax').value = d.max;
  lrMaxPicked = !!(d && d.max_picked);
  $('lrTitle').value = (d && d.title) || '';
  setLongPhoto(d && d.photo);
  drawSegs();
  followDur();
}

function setLongPhoto(p) {
  lrPhoto = p && p.id ? { id: p.id, filename: p.filename || '' } : null;
  $('lrRefThumb').hidden = !lrPhoto;
  if (lrPhoto) $('lrRefThumb').src = `api/library/photos/${lrPhoto.id}/file`;
  $('lrRefLabel').textContent = lrPhoto ? lrPhoto.filename : 'No photo chosen';
}

on('lrPickPhoto', 'click', () => choosePhoto('Who is speaking?', (p) => {
  setLongPhoto(p);
  saveLongDraft(); syncGo();
}, 'Pick the photo that becomes the first frame. Newest first.'));

/** "131/130 · too long": the count says it in words as well as in red. */
const segCount = (len, max) => `${len}/${max}${len > max ? ' · too long' : ''}`;

function drawSegs() {
  const max = lrMaxChars(), last = lrSegs.length - 1;
  $('lrSegs').innerHTML = lrSegs.map((t, i) => {
    const len = t.trim().length;
    return `<div class="sb lrseg${len > max ? ' over' : ''}">
      <span class="ix num" aria-hidden="true">${i + 1}</span>
      <div style="min-width:0">
        <textarea rows="2" data-i="${i}" aria-label="Line ${i + 1}">${esc(t)}</textarea>
        <div class="sb-f">
          <span class="mono num ${len > max ? 'cnt-bad' : 'cnt-ok'}" data-c="${i}">${segCount(len, max)}</span>
          <span class="spacer"></span>
          <button class="ib sm" type="button" data-up="${i}" aria-label="Move line ${i + 1} up" title="Move up"
                  ${i ? '' : 'disabled'}>${ic('arrow_up', 15)}</button>
          <button class="ib sm" type="button" data-dn="${i}" aria-label="Move line ${i + 1} down" title="Move down"
                  ${i < last ? '' : 'disabled'}>${ic('arrow_down', 15)}</button>
          <button class="ib sm bad" type="button" data-rm="${i}" aria-label="Remove line ${i + 1}"
                  title="Remove this line">${ic('x', 15)}</button>
        </div>
      </div></div>`;
  }).join('');
  paintSegSum();
}

function paintSegSum() {
  const n = lrLines().length, max = lrMaxChars();
  const over = lrSegs.filter(x => x.trim().length > max).length;
  $('lrSegBar').hidden = !lrSegs.length;
  $('cLong').textContent = n ? String(n) : '';
  $('lrSegSum').textContent = !n ? ''
    : `${n} clip${n === 1 ? '' : 's'} · ${fmtDur(n * lrDur())} before cuts`
      + (over ? ` · ${over} too long` : '');
  paintGoSum(); syncGo();
}

on('lrSegs', 'input', (e) => {
  const ta = e.target.closest('textarea[data-i]'); if (!ta) return;
  const i = Number(ta.dataset.i), max = lrMaxChars(), len = ta.value.trim().length;
  lrSegs[i] = ta.value;
  ta.closest('.lrseg').classList.toggle('over', len > max);
  const c = $('lrSegs').querySelector(`[data-c="${i}"]`);
  if (c) { c.textContent = segCount(len, max); c.className = `mono num ${len > max ? 'cnt-bad' : 'cnt-ok'}`; }
  saveLongDraftSoon(); paintSegSum();
});
on('lrSegs', 'click', (e) => {
  const b = e.target.closest('button'); if (!b || b.disabled) return;
  const swap = (a, c) => { [lrSegs[a], lrSegs[c]] = [lrSegs[c], lrSegs[a]]; };
  let focus = null;
  if (b.dataset.up) { swap(+b.dataset.up, +b.dataset.up - 1); focus = `[data-up="${+b.dataset.up - 1}"]`; }
  else if (b.dataset.dn) { swap(+b.dataset.dn, +b.dataset.dn + 1); focus = `[data-dn="${+b.dataset.dn + 1}"]`; }
  else if (b.dataset.rm) lrSegs.splice(+b.dataset.rm, 1);
  else return;
  drawSegs(); saveLongDraft();
  // Keep the keyboard where it was: on the same arrow, now one line along.
  const f = focus && $('lrSegs').querySelector(focus);
  if (f && !f.disabled) f.focus();
});
on('lrAddSeg', 'click', () => {
  lrSegs.push(''); drawSegs(); saveLongDraft();
  const all = $('lrSegs').querySelectorAll('textarea');
  if (all.length) all[all.length - 1].focus();
});
on('lrClearSegs', 'click', async () => {
  if (!await ask({ title: 'Clear the lines?', yes: 'Clear', danger: true,
                   why: 'The script above stays — split it again to get them back.' })) return;
  lrSegs = []; lrSplitSnapshot = ''; drawSegs(); saveLongDraft();
});

async function splitScript(quiet) {
  const text = $('lrScript').value.trim();
  if (!text) { if (!quiet) { toast('Paste the script first'); $('lrScript').focus(); } return; }
  const edited = lrSegs.some(x => x.trim()) && JSON.stringify(lrSegs) !== lrSplitSnapshot;
  if (edited && !await ask({ title: 'Split the script again?', yes: 'Split again',
                             why: 'This replaces the lines below, your edits included.' })) return;
  try {
    const r = await api('api/longreels/split', 'POST', { text, max_chars: lrMaxChars() });
    lrSegs = r.segments || [];
    lrSplitSnapshot = JSON.stringify(lrSegs);
    drawSegs(); saveLongDraft();
    if (!quiet) toast(`${lrSegs.length} clip${lrSegs.length === 1 ? '' : 's'}`, { kind: 'ok',
      body: 'Read them through: each line is spoken in one clip, so it should end where a breath would.' });
  } catch (e) { oops(e); }
}
on('lrSplit', 'click', () => splitScript(false));
on('lrMax', 'change', () => {
  lrMaxPicked = true;
  // Untouched lines follow the new length; edited ones are only re-counted.
  if (lrSegs.length && JSON.stringify(lrSegs) === lrSplitSnapshot) splitScript(true);
  else drawSegs();
  saveLongDraft();
});
on('lrScript', 'input', saveLongDraftSoon);
on('lrTitle', 'input', saveLongDraftSoon);
on('lrTplEdit', 'click', () => $('tplEdit').click());

async function startLongReel() {
  if ($('go').disabled) return;
  $('genErr').textContent = '';
  const lines = lrLines();
  const ok = await ask({
    title: `Generate ${lines.length} clips for one long reel?`,
    yes: 'Start',
    why: `Each line is one ${model.label} clip of the same photo, billed to your own `
       + 'project. When the last one is done they are cut together'
       + (lrState.captions ? ' and captioned' : '') + ', and the reel lands in Clips. '
       + 'It runs on the server — you can close this tab.' });
  if (!ok) return;
  const b = $('go');
  b.disabled = true; b.textContent = 'Queueing…';
  try {
    const r = await api('api/longreels', 'POST', {
      workspace_id: ws, mode: 'generate', model_id: model.id, photo_id: lrPhoto.id,
      segments: lines, duration_seconds: Number($('dur').value) || undefined,
      editor: lrState.editor, options: lrOptions(lrState), title: $('lrTitle').value.trim(),
    });
    toast(`${r.count} clips queued for one long reel`, { kind: 'work',
      body: 'Follow it under Long reels, in the live feed.' });
    lrSegs = []; lrSplitSnapshot = '';
    $('lrScript').value = ''; $('lrTitle').value = '';
    drawSegs(); saveLongDraft();
    lrPage = 0; refreshLongReels(); refreshGenerations();
  } catch (e) {
    $('genErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { b.disabled = false; syncGo(); }
}

/* ---- the list of long reels, in Create ---- */

async function refreshLongReels() {
  if (!ws || tab !== 'create') return;
  if (genMode === 'long' && lrDraftWs !== ws) restoreLongDraft();
  let d;
  try { d = await api('api/longreels?' + q({ limit: LR_PER, offset: lrPage * LR_PER })); }
  catch { return; }
  lrBusy = !!d.any_active;
  if (d.limits) lrLimits = d.limits;
  if (d.ai_est_usd != null) lrAiEst = d.ai_est_usd;
  const last = Math.max(0, Math.ceil((d.total || 0) / LR_PER) - 1);
  if (lrPage > last) { lrPage = last; return refreshLongReels(); }
  feedCount.lr = d.total || 0;
  feedCount.lrWorking = (d.longreels || []).filter(r => LR_ACTIVE.includes(r.status)).length;
  feedCount.lrAttn = (d.longreels || []).filter(r => r.status === 'needs_attention').length;
  $('lrHead').hidden = !d.total;
  drawShortPager($('lrPager'), lrPage, d.total || 0, LR_PER, 'lp');
  // An open list of notes stays open: the poll redraws every few seconds.
  const open = new Set($$('#lrList details[open]').map(x => x.dataset.id));
  const html = (d.longreels || []).map(lrCard).join('');
  if ((html || feedFilter !== 'reels') && setHtml($('lrList'), html))
    for (const det of $$('#lrList details')) if (open.has(det.dataset.id)) det.open = true;
  paintFeed();
}

function lrCard(r) {
  const active = LR_ACTIVE.includes(r.status);
  const p = r.progress;
  const kind = r.status === 'done' ? 'ready' : r.status === 'failed' ? 'failed'
    : r.status === 'needs_attention' ? 'attn' : r.status === 'cancelled' ? 'off'
    : r.status === 'queued' || r.status === 'waiting' && p && !p.working ? 'queued' : 'working';
  let label = LR_LABEL[r.status] || r.status;
  if (r.status === 'editing' && r.editor === 'gemini') label = 'Gemini is cutting';
  if (r.status === 'waiting' && p) label = `making clips · ${p.done}/${r.parts}`;

  const meta = [`${r.parts} clips`, r.kind === 'combine' ? 'combined' : 'from a script',
                r.editor === 'gemini' ? 'AI editor' : 'free editor'];
  if (r.status === 'done' && r.job && r.job.duration) meta.push(fmtDur(r.job.duration));

  let bar = '';
  if (p && (r.status === 'waiting' || r.status === 'needs_attention')) {
    const pct = (n) => (r.parts ? n / r.parts * 100 : 0).toFixed(2) + '%';
    bar = `<div class="bar" aria-hidden="true"><i class="b-ok" style="width:${pct(p.done)}"></i>`
        + `<i class="b-bad" style="width:${pct(p.failed)}"></i>`
        + `<i class="b-run" style="width:${pct(p.working)}"></i></div>`
        + `<div class="legend num"><span class="ok">${ic('check_circle', 13)}${p.done} of ${r.parts} done</span>`
        + (p.failed ? `<span class="bad">${ic('x_circle', 13)}${p.failed} failed</span>` : '')
        + (p.working ? `<span class="run">${ic('loader', 13, 'spin')}${p.working} working</span>` : '')
        + '</div>';
  } else if (active || r.status === 'done') {
    const steps = r.options && r.options.captions === false
      ? ['Join', 'Listen', 'Cut'] : ['Join', 'Listen', 'Cut', 'Caption'];
    const at = r.status === 'done' ? steps.length : LR_STEPS.indexOf(r.status);
    bar = `<ol class="stepper" aria-label="Steps">${steps.map((x, i) => {
      const done = i < at, now = i === at && active;
      return `<li class="st${done ? ' done' : now ? ' active' : ''}"${now ? ' aria-current="step"' : ''}>
        <span class="st-i">${done ? ic('check', 13) : now ? ic('loader', 13, 'spin') : `<span class="num">${i + 1}</span>`}</span>
        ${x}${done ? '<span class="sr"> (done)</span>' : ''}</li>`;
    }).join('')}</ol>`;
  }

  const b = [];
  const failed = p ? p.failed : 0;
  if (failed && (r.status === 'waiting' || r.status === 'needs_attention'))
    b.push(`<button class="btn btn-sec btn-sm" type="button" data-lretry="${r.id}">${ic('retry', 14)}Retry ${failed} failed</button>`);
  else if (r.status === 'failed' || r.status === 'cancelled')
    b.push(`<button class="btn btn-sec btn-sm" type="button" data-lretry="${r.id}">${ic('retry', 14)}Try again</button>`);
  if (r.status === 'done' && r.job && r.job.status === 'done') {
    b.push(`<button class="btn btn-sec btn-sm" type="button" data-lopen="${r.job_id}">${ic('play', 13)}Watch</button>`);
    b.push(`<a class="btn btn-pri btn-sm" href="api/jobs/${r.job_id}/download" download>${ic('download', 14)}Download</a>`);
  }
  if (r.status === 'done') {
    const other = r.editor === 'gemini' ? 'rules' : 'gemini';
    b.push(`<button class="btn btn-gh btn-sm" type="button" data-lrecut="${r.id}" data-ed="${other}">${
      ic('scissors', 14)}Re-cut ${other === 'gemini' ? 'with Gemini' : 'with the free editor'}</button>`);
  }
  if (active || r.status === 'needs_attention')
    b.push(`<button class="btn btn-bad btn-sm" type="button" data-lcancel="${r.id}">Cancel</button>`);
  else b.push(`<button class="ib sm bad" type="button" data-ldel="${r.id}" aria-label="Remove from this list"
    title="Remove from this list">${ic('trash', 15)}</button>`);

  const err = r.error && r.status !== 'done'
    ? `<div class="errline${r.status === 'needs_attention' ? ' is-warn' : ''}">${ic('alert', 14)}<span>${esc(r.error)}</span></div>` : '';
  const notes = (r.notes || []).length
    ? `<details class="lrnotes" data-id="${r.id}"><summary class="disc">${ic('chevron_right', 14)}Editor’s notes (${r.notes.length})</summary>`
      + `<ul class="notes">${r.notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul></details>` : '';
  // A clip the model refused: its line, why, and a way to say it differently.
  const fixable = r.status === 'waiting' || r.status === 'needs_attention' || r.status === 'failed';
  const fparts = fixable && (r.failed_parts || []).length
    ? `<ul class="lrfail">${r.failed_parts.map(f => `<li>
        <div class="grow"><b>Clip ${f.n}</b><span class="mut"> · ${esc(String(f.error)
          .replace(/^the model reported failed:\s*/i, '').replace(/\s*If you think this was an error, send feedback\.?/i, ''))}</span>
          <q>${esc(f.text)}</q></div>
        <button class="btn btn-sec btn-sm" type="button" data-lpart="${r.id}" data-gid="${escAttr(f.id)}"
          data-n="${f.n}" data-text="${escAttr(f.text)}">${ic('pencil', 14)}Rewrite line</button></li>`).join('')}</ul>` : '';
  const poster = r.job && r.job.has_poster && r.job_id
    ? `<img src="api/jobs/${r.job_id}/poster" alt="" loading="lazy">` : ic('film', 18);
  return `<article class="reel${kind === 'failed' ? ' bad' : kind === 'attn' ? ' attn' : ''}">
    <div class="rp">${poster}</div>
    <div class="reel-b">
      <div class="reel-h">
        <h3 title="${escAttr(r.title)}">${esc(r.title)}</h3>${chip(kind, cap1(label))}
        <div class="reel-acts">${b.join('')}</div>
      </div>
      <div class="mono mut">${esc(meta.join(' · '))}</div>${bar}${err}${fparts}${notes}
    </div></article>`;
}

on('lrPager', 'click', (e) => {
  const b = e.target.closest('[data-lp]'); if (!b || b.disabled) return;
  lrPage = Math.max(0, Number(b.dataset.lp));
  refreshLongReels();
});

on('lrList', 'click', async (e) => {
  const t = (k) => e.target.closest(`[data-${k}]`);
  const retry = t('lretry'), cancel = t('lcancel'), del = t('ldel');
  const open = t('lopen'), recut = t('lrecut'), part = t('lpart');
  try {
    if (part) {
      const old = part.dataset.text;
      const text = await ask({
        title: `Rewrite clip ${part.dataset.n}`, multiline: true, value: old, yes: 'Make this clip again',
        why: 'Only this clip is made again, with the new line. The other clips stay as they are, and the '
           + 'reel is cut together when it lands. Say the same thing in other words — leave out famous '
           + 'names, brands and anything else the model refused.' });
      if (text === null || !text.trim()) return;
      if (text.trim() === old.trim()) {
        toast('That is the same line', { body: 'The model would refuse it again. Change the words, or use Retry.' });
        return;
      }
      await api(`api/longreels/${part.dataset.lpart}/parts/${part.dataset.gid}`, 'POST', { text: text.trim() });
      toast(`Making clip ${part.dataset.n} again`, { kind: 'work',
        body: 'With the new line. The reel is cut together when it lands.' });
    } else if (retry) {
      const r = await api(`api/longreels/${retry.dataset.lretry}/retry`, 'POST');
      const n = (r.retrying_clips || []).length;
      toast(n ? `Retrying ${n} clip${n === 1 ? '' : 's'}` : 'Trying again', { kind: 'work' });
    } else if (cancel) {
      if (!await ask({ title: 'Cancel this long reel?', danger: true, yes: 'Cancel it',
                       why: 'Clips not yet sent to the model are cancelled. Ones already '
                          + 'generating finish, are billed either way, and stay in Clips.' })) return;
      await api(`api/longreels/${cancel.dataset.lcancel}/cancel`, 'POST');
      toast('Cancelled', { kind: 'ok' });
    } else if (del) {
      if (!await ask({ title: 'Remove it from this list?', yes: 'Remove',
                       why: 'Only the record goes. The finished reel, if there is one, '
                          + 'stays in Clips.' })) return;
      await api(`api/longreels/${del.dataset.ldel}`, 'DELETE');
    } else if (open) {
      openPreview(await api(`api/jobs/${open.dataset.lopen}`));
      return;
    } else if (recut) {
      const ed = recut.dataset.ed;
      if (!await ask({ title: ed === 'gemini' ? 'Re-cut it with Gemini?' : 'Re-cut it with the free editor?',
                       yes: 'Re-cut',
                       why: 'The same clips, cut again. The result is a new clip, so you can '
                          + 'compare the two — this one stays as it is.' })) return;
      await api(`api/longreels/${recut.dataset.lrecut}/reassemble`, 'POST', { editor: ed });
      toast('Re-cutting', { kind: 'work', body: 'The new version shows up as a separate clip.' });
      lrPage = 0;
    } else return;
    refreshLongReels(); refreshGenerations();
  } catch (ex) { oops(ex); }
});

/* ---- Clips → Combine into a long reel ---- */

const lrcUsable = (c) => c.status === 'done' && c.has_source;

// ------------------------------------------------------------- caption styles
// The looks live in the n8n workflow (ass-generator.js); the API lists them
// with a poster and a short loop each, rendered by workflow/build-previews.sh.
let capStyles = null;
let styleDone = null;
const curStyle = () => (spaces || []).find(s => s.id === ws)?.caption_style || 'classic';
const styleName = (k) => (capStyles || []).find(s => s.key === k)?.name || 'Classic';
async function loadStyles() {
  if (!capStyles) capStyles = (await api('api/caption-styles')).styles;
  return capStyles;
}
function paintStyleBtns() {
  const paint = () => { for (const id of ['wsStyleBtn', 'wsStyleBtn2']) $(id).querySelector('b').textContent = styleName(curStyle()); };
  paint();
  if (!capStyles) loadStyles().then(paint).catch(() => {});
}
async function openStylePicker({ title, why, yes, current, done }) {
  try { await loadStyles(); } catch (e) { return oops(e); }
  $('styleTitle').textContent = title;
  $('styleWhy').textContent = why;
  $('styleGo').querySelector('span').textContent = yes;
  $('styleErr').textContent = '';
  $('styleGrid').innerHTML = capStyles.map(s => `
    <label class="sttile">
      <input type="radio" name="cstyle" class="sr" value="${escAttr(s.key)}"${s.key === current ? ' checked' : ''}>
      <span class="st-m"><img src="${escAttr(s.poster)}" alt="" loading="lazy">
        <video muted loop playsinline preload="none" data-src="${escAttr(s.video)}"></video>
        <span class="st-on"><i data-ic="check" data-s="12"></i>Selected</span></span>
      <b>${esc(s.name)}</b><small>${esc(s.blurb)}</small>
    </label>`).join('');
  hydrate($('styleGrid'));
  styleDone = done;
  openModal('styleModal');
}
function stylePlay(tile, on) {
  const v = tile && tile.querySelector('video');
  if (!v) return;
  if (on && !REDUCED.matches) {
    if (!v.src) v.src = v.dataset.src;
    v.play().then(() => tile.classList.add('playing')).catch(() => {});
  } else { v.pause(); tile.classList.remove('playing'); }
}
const sg = $('styleGrid');
sg.addEventListener('pointerover', (e) => stylePlay(e.target.closest('.sttile'), true));
sg.addEventListener('pointerout', (e) => {
  const t = e.target.closest('.sttile');
  if (t && !t.contains(e.relatedTarget)) stylePlay(t, false);
});
sg.addEventListener('focusin', (e) => stylePlay(e.target.closest('.sttile'), true));
sg.addEventListener('focusout', (e) => stylePlay(e.target.closest('.sttile'), false));
function closeStyles() {
  for (const v of sg.querySelectorAll('video')) v.pause();
  closeModal('styleModal');
}
on('styleX', 'click', closeStyles);
on('styleCancel', 'click', closeStyles);
on('styleGo', 'click', async () => {
  const key = sg.querySelector('input:checked')?.value;
  if (!key) { $('styleErr').textContent = 'Pick a style first.'; return; }
  const b = $('styleGo');
  b.disabled = true;
  try { await styleDone(key); closeStyles(); }
  catch (e) { $('styleErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : ''); }
  finally { b.disabled = false; }
});
function pickWsStyle() {
  const w = (spaces || []).find(s => s.id === ws);
  if (!w) return;
  openStylePicker({
    title: 'Caption style', yes: 'Use this style', current: w.caption_style || 'classic',
    why: `New clips in ${w.name} get this style — uploads, generations and long reels. `
       + 'Clips already made keep theirs: tick them in Clips and choose Caption style to change them.',
    done: async (key) => {
      await api(`api/workspaces/${w.id}`, 'PATCH', { caption_style: key });
      w.caption_style = key;
      paintStyleBtns();
      toast(`New clips get ${styleName(key)}`);
    },
  });
}
on('wsStyleBtn', 'click', pickWsStyle);
on('wsStyleBtn2', 'click', pickWsStyle);
on('selStyle', 'click', () => {
  const ids = [...picked];
  if (!ids.length) return;
  openStylePicker({
    title: ids.length === 1 ? 'Caption style for this clip' : `Caption style for ${ids.length} clips`,
    yes: 'Re-render', current: null,
    why: 'They are rendered again in this style from their saved captions. It is free — nothing is '
       + 'transcribed again — and any words you corrected stay corrected.',
    done: async (key) => {
      const d = await api('api/jobs/restyle', 'POST', { job_ids: ids, style: key });
      picked.clear(); paintSel(); drawList(); nudge();
      const n = d.queued.length;
      toast(`${n} clip${n === 1 ? '' : 's'} re-rendering in ${styleName(key)}`, {
        kind: 'work',
        body: d.skipped.length ? `${d.skipped.length} skipped — ${d.skipped[0].reason}` : 'Each takes a few seconds.' });
    },
  });
});

on('selLong', 'click', async () => {
  const ids = [...picked];
  if (ids.length < 2) {
    toast('Tick at least two clips', { body: 'Tick them in the order they should play — you can reorder them next.' });
    return;
  }
  let d, info;
  try {
    [d, info] = await Promise.all([
      api('api/longreels/clips?' + new URLSearchParams({ ids: ids.join(',') })),
      api('api/longreels?' + q({ limit: 1 })),
    ]);
    if (!google) google = await api('api/google').catch(() => null);
  } catch (e) { return oops(e); }
  if (info.limits) lrLimits = info.limits;
  if (info.ai_est_usd != null) lrAiEst = info.ai_est_usd;
  const byId = new Map((d.clips || []).map(c => [c.id, c]));
  lrcClips = ids.map(id => byId.get(id)).filter(Boolean);
  $('lrcTitle').value = '';
  $('lrcErr').textContent = '';
  lrcState.onchange = drawCombine;
  lrcPaint = cutControls($('lrcCut'), lrcState);
  drawCombine();
  openModal('lrModal');
});

function drawCombine() {
  const ok = lrcClips.filter(lrcUsable);
  const total = ok.reduce((n, c) => n + (c.duration || 0), 0);
  const left = lrcClips.length - ok.length;
  $('lrcList').innerHTML = lrcClips.map((c, i) => {
    const why = c.status !== 'done' ? 'not finished' : !c.has_source ? 'its original file is gone' : '';
    return `<div class="crow${why ? ' out' : ''}">
      <span class="mono mut num" aria-hidden="true">${i + 1}</span>
      <span class="lthumb">${c.has_poster ? `<img src="api/jobs/${c.id}/poster" alt="" loading="lazy">` : ic('film', 16)}</span>
      <div style="min-width:0">
        <div class="ct" title="${escAttr(c.line || c.filename)}">${esc(c.line || c.filename)}</div>
        <div class="cm mono mut">${c.line ? esc(c.filename) + ' · ' : ''}${c.duration ? c.duration.toFixed(1) + 's' : ''}</div>
        ${why ? `<div class="ce">${ic('alert', 13)}<span>${why} — left out</span></div>` : ''}
      </div>
      <div class="row ca" style="gap:2px">
        <button class="ib sm" type="button" data-cup="${i}" aria-label="Move clip ${i + 1} up" title="Move up" ${i ? '' : 'disabled'}>${ic('arrow_up', 15)}</button>
        <button class="ib sm" type="button" data-cdn="${i}" aria-label="Move clip ${i + 1} down" title="Move down" ${i < lrcClips.length - 1 ? '' : 'disabled'}>${ic('arrow_down', 15)}</button>
        <button class="ib sm bad" type="button" data-crm="${i}" aria-label="Leave clip ${i + 1} out" title="Leave it out">${ic('x', 15)}</button>
      </div></div>`;
  }).join('');
  $('lrcSum').textContent = `${ok.length} clip${ok.length === 1 ? '' : 's'} · ${fmtDur(total) || '0s'} before cuts`
    + (left ? ` · ${left} left out` : '');
  const why = ok.length < lrLimits.min_parts ? `Needs at least ${lrLimits.min_parts} finished clips`
    : ok.length > lrLimits.max_parts ? `At most ${lrLimits.max_parts} clips`
    : total > lrLimits.max_seconds + 1 ? `At most ${lrLimits.max_seconds} seconds in all` : '';
  $('lrcGo').disabled = !!why;
  $('lrcGo').title = why;
  $('lrcGo').innerHTML = `${ic('merge')}Combine${lrcState.editor === 'gemini' ? ' with Gemini' : ''}`;
  $('lrcErr').textContent = why;
}

on('lrcList', 'click', (e) => {
  const b = e.target.closest('button'); if (!b || b.disabled) return;
  const swap = (a, c) => { [lrcClips[a], lrcClips[c]] = [lrcClips[c], lrcClips[a]]; };
  if (b.dataset.cup) swap(+b.dataset.cup, +b.dataset.cup - 1);
  else if (b.dataset.cdn) swap(+b.dataset.cdn, +b.dataset.cdn + 1);
  else if (b.dataset.crm) lrcClips.splice(+b.dataset.crm, 1);
  else return;
  drawCombine();
});
on('lrcOldest', 'click', () => { lrcClips.sort((a, b) => a.created_at - b.created_at); drawCombine(); });
on('lrcNewest', 'click', () => { lrcClips.sort((a, b) => b.created_at - a.created_at); drawCombine(); });
on('lrcCancel', 'click', () => closeModal('lrModal'));
on('lrcGo', 'click', async () => {
  const ids = lrcClips.filter(lrcUsable).map(c => c.id);
  const b = $('lrcGo');
  b.disabled = true;
  try {
    await api('api/longreels', 'POST', {
      workspace_id: ws, mode: 'combine', job_ids: ids, editor: lrcState.editor,
      options: lrOptions(lrcState), title: $('lrcTitle').value.trim() });
    closeModal('lrModal');
    picked.clear(); paintSel(); drawList();
    toast('Combining into one reel', { kind: 'work',
      body: 'It shows up in this list within a few seconds and takes a couple of minutes. '
          + 'Create → Long reels shows each step.' });
    nudge();
  } catch (e) {
    $('lrcErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    b.disabled = false;
  }
});

/* ─────────────────── the template this workspace will use ─────────────────── */
/*
   Three levels: this workspace's own, then the account-wide one from Settings,
   then the built-in. A workspace is usually a client or a campaign, so most
   inherit one house style while the odd one differs — without either having to
   be retyped. The composer says which is in force, because "why does this batch
   sound wrong" is otherwise unanswerable from the page.
*/

let tplInfo = null;

const TPL_SOURCE_LABEL = {
  workspace: 'this workspace’s own prompt template',
  account: 'your account prompt template',
  'built-in': 'the built-in prompt template',
};

async function refreshTemplate() {
  if (!ws) return;
  try { tplInfo = await api(`api/workspaces/${ws}/template`); }
  catch { tplInfo = null; return; }
  $('tplSource').textContent = TPL_SOURCE_LABEL[tplInfo.source] || 'your prompt template';
  $('lrTplSource').textContent = $('tplSource').textContent;
  $('tplEdit').textContent = tplInfo.own ? 'Edit this workspace’s template'
                                         : 'Give this workspace its own';
}

on('tplEdit', 'click', async () => {
  if (!ws) return;
  try { tplInfo = await api(`api/workspaces/${ws}/template`); } catch (e) { return oops(e); }
  $('wsTpl').value = tplInfo.body;
  $('wsTplErr').textContent = '';
  $('wsTplWhy').textContent = tplInfo.own
    ? 'This workspace has its own template. Batches started here use it instead of your account one.'
    : `Currently inheriting ${TPL_SOURCE_LABEL[tplInfo.source]}. Saving here makes a copy that only this workspace uses.`;
  $('wsTplHint').textContent =
    `Must contain ${tplInfo.placeholder} exactly once. Up to ${tplInfo.max_length} characters.`;
  $('wsTplInherit').hidden = !tplInfo.own;
  openModal('wsTplModal');
  setTimeout(() => $('wsTpl').focus(), 40);
});

on('wsTplSave', 'click', async () => {
  const b = $('wsTplSave');
  $('wsTplErr').textContent = '';
  b.disabled = true; b.textContent = 'Saving…';
  try {
    await api(`api/workspaces/${ws}/template`, 'PUT', { body: $('wsTpl').value });
    closeModal('wsTplModal');
    await refreshTemplate();
    toast('Saved for this workspace', { kind: 'ok',
      body: 'Batches started here use it from now on. Ones already queued keep '
          + 'the prompt they were rendered with.' });
  } catch (e) {
    $('wsTplErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
  } finally { b.disabled = false; b.textContent = 'Save for this workspace'; }
});

on('wsTplInherit', 'click', async () => {
  if (!await ask({ title: 'Go back to your account template?', danger: true,
                   yes: 'Use the account one',
                   why: 'This workspace’s own wording is discarded. Clips already '
                      + 'generated are unaffected.' })) return;
  try {
    await api(`api/workspaces/${ws}/template`, 'DELETE');
    closeModal('wsTplModal');
    await refreshTemplate();
    toast('Back to your account template', { kind: 'ok' });
  } catch (e) { $('wsTplErr').textContent = e.message; }
});

on('wsTplCancel', 'click', () => closeModal('wsTplModal'));

/* ---- the live feed: what is filtered in, and what it all adds up to ---- */

const feedCount = { lr: 0, lrWorking: 0, lrAttn: 0, batches: 0, batchWorking: 0,
                    gens: 0, genWorking: 0, genFailed: 0 };
let feedFilter = 'all';

function paintFeed() {
  const f = feedFilter, c = feedCount;
  $('fnLr').textContent = c.lr || '';
  $('fnBatch').textContent = c.batches || '';
  $('fnGens').textContent = c.gens || '';
  // In "All" an empty section simply is not there; asked for by name, it says so.
  $('secLr').hidden = f === 'all' ? !c.lr : f !== 'reels';
  $('secBatch').hidden = f === 'all' ? !c.batches : f !== 'batches';
  $('secGens').hidden = f !== 'all' && f !== 'clips';
  $('lrHead').hidden = !c.lr && f !== 'reels';
  $('batchHead').hidden = !c.batches && f !== 'batches';
  if (f === 'reels' && !c.lr)
    setHtml($('lrList'), '<div class="empty flat"><b>No long reels yet</b>Choose Long reel in the composer, or combine clips from Clips.</div>');
  if (f === 'batches' && !c.batches)
    setHtml($('batches'), '<div class="empty flat"><b>No batches yet</b>Choose Batch in the composer to pair images with voice-overs.</div>');
  const working = c.lrWorking + c.batchWorking + c.genWorking, attn = c.lrAttn + c.genFailed;
  setHtml($('feedChips'), (working ? chip('working', `${working} working`) : '')
    + (attn ? chip('attn', `${attn} need${attn === 1 ? 's' : ''} you`) : ''));
}
on('feedTabs', 'click', (e) => {
  const b = e.target.closest('[data-f]'); if (!b) return;
  feedFilter = b.dataset.f;
  segOn($('feedTabs'), 'f', feedFilter);
  // An empty-state message is not a list: let the next draw replace it.
  if (feedFilter !== 'reels' && !feedCount.lr) setHtml($('lrList'), '');
  if (feedFilter !== 'batches' && !feedCount.batches) setHtml($('batches'), '');
  paintFeed();
});

async function refreshBatches() {
  if (!ws || tab !== 'create') return;
  let d;
  try { d = await api('api/batches?' + q({ limit: BATCH_PER, offset: batchPage * BATCH_PER })); }
  catch { return; }
  const list = d.batches || [];
  // Whether anything anywhere is running, not just on this page — otherwise
  // paging away from the active batch would slow the poll to a crawl.
  batchBusy = !!d.any_working;
  const last = Math.max(0, Math.ceil((d.total || 0) / BATCH_PER) - 1);
  if (batchPage > last) { batchPage = last; return refreshBatches(); }
  feedCount.batches = d.total || 0;
  feedCount.batchWorking = list.filter(b => !b.finished).length;
  drawShortPager($('batchPager'), batchPage, d.total || 0, BATCH_PER, 'bp');
  const pct = (n, total) => (total ? (n / total * 100).toFixed(2) : 0) + '%';
  if (list.length || feedFilter !== 'batches') setHtml($('batches'), list.map(b => {
    const state = !b.finished ? chip('working', `${b.working} working`)
      : b.failed ? chip('failed', `${b.failed} failed`) : chip('ready', 'Complete');
    return `<article class="reel">
      <div class="rp">${ic('layers', 18)}</div>
      <div class="reel-b">
        <div class="reel-h">
          <h3>${b.total} pair${b.total === 1 ? '' : 's'}</h3>${state}
          <div class="reel-acts">
            ${b.failed ? `<button class="btn btn-sec btn-sm" type="button" data-bretry="${b.batch_id}">${ic('retry', 14)}Retry ${b.failed}</button>` : ''}
            ${!b.finished ? `<button class="btn btn-bad btn-sm" type="button" data-bcancel="${b.batch_id}">Cancel queued</button>` : ''}
          </div>
        </div>
        <div class="bar" aria-hidden="true">
          <i class="b-ok" style="width:${pct(b.done, b.total)}"></i>
          <i class="b-bad" style="width:${pct(b.failed, b.total)}"></i>
          <i class="b-run" style="width:${pct(b.working, b.total)}"></i>
        </div>
        <div class="legend num">
          <span class="ok">${ic('check_circle', 13)}${b.done} of ${b.total} done</span>
          ${b.failed ? `<span class="bad">${ic('x_circle', 13)}${b.failed} failed</span>` : ''}
          ${b.working ? `<span class="run">${ic('loader', 13, 'spin')}${b.working} working</span>` : ''}
        </div>
      </div></article>`;
  }).join(''));
  paintFeed();
}

on('batchPager', 'click', (e) => {
  const b = e.target.closest('[data-bp]'); if (!b || b.disabled) return;
  batchPage = Math.max(0, Number(b.dataset.bp));
  refreshBatches();
});
on('gensPager', 'click', (e) => {
  const b = e.target.closest('[data-gp]'); if (!b || b.disabled) return;
  genPage = Math.max(0, Number(b.dataset.gp));
  refreshGenerations();
});

$('batches').addEventListener('click', async (e) => {
  const retry = e.target.closest('[data-bretry]');
  const cancel = e.target.closest('[data-bcancel]');
  try {
    if (retry) {
      const r = await api(`api/batches/${retry.dataset.bretry}/retry?` + q(), 'POST');
      toast(`Retrying ${r.retrying}`, { kind: 'work' });
    } else if (cancel) {
      if (!await ask({ title: 'Cancel what has not started?', danger: true,
                       yes: 'Cancel those',
                       why: 'Clips already sent to Veo are left to finish — they are '
                          + 'billed either way.' })) return;
      const r = await api(`api/batches/${cancel.dataset.bcancel}/cancel?` + q(), 'POST');
      toast(`${r.cancelled} cancelled`, { body: r.note, kind: 'ok' });
    } else return;
    refreshBatches(); refreshGenerations(); refreshPlan();
  } catch (ex) { oops(ex); }
});

/** m:ss, for a clock on a tile. */
const clock = (s) => { s = Math.max(0, Math.round(s || 0)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };

/* What a generation is doing, in words a person would use. */
const GEN_STATE = {
  queued:      ['queued',  'clock',  'Waiting for a slot'],
  submitting:  ['working', 'loader', 'Warming up the model'],
  generating:  ['working', 'loader', 'Generating'],
  downloading: ['working', 'loader', 'Downloading the clip'],
  cancelled:   ['off',     'ban',    'Cancelled'],
};

function genTile(g) {
  const st = g.status, busy = GEN_BUSY.includes(st);
  const bits = [g.model_id.replace('-generate-preview', '').replace('-generate-001', ''),
                `${g.duration_seconds}s`, g.resolution, g.aspect_ratio,
                g.generate_audio ? 'audio' : 'silent'].filter(Boolean);
  const done = st === 'done' && g.job_id;
  const art = done && g.has_poster
    ? `<img class="art" src="api/jobs/${g.job_id}/poster" alt="" loading="lazy">`
    : `<div class="art ph-art">${ic('film', 22)}</div>`;
  const kind = st === 'done' ? 'ready' : st === 'failed' ? 'failed' : (GEN_STATE[st] || ['neutral'])[0];
  let mid = '';
  if (st === 'failed') {
    mid = `<div class="t-ctr fail">${ic('x_circle', 22)}<span class="errt">${esc(g.error || 'Failed')}</span>
      ${g.error_hint ? `<span class="errh">${esc(g.error_hint)}</span>` : ''}
      <button class="gb pri" type="button" data-retry="${g.id}">${ic('retry', 14)}Retry</button></div>`;
  } else if (GEN_STATE[st]) {
    const [, icon, words] = GEN_STATE[st];
    const t = st === 'generating' && g.submitted_at
      ? `<span class="tclock num">${clock(Date.now() / 1000 - g.submitted_at)}</span>` : '';
    mid = `<div class="t-ctr">${ic(icon, 22, busy && icon === 'loader' ? 'spin' : '')}
      <span style="font-size:12.5px;font-weight:600">${words}</span>${t}</div>`;
  }
  const label = st === 'done' ? 'Ready' : cap1(GEN_LABEL[st] || st);
  return `<div class="tile mtile${done ? ' vid' : ''}" ${done ? `data-job="${g.job_id}"` : ''}
      ${g.job_id && g.duration_seconds ? `style="--pd:${g.duration_seconds}s"` : ''}>
    <div class="poster">${art}${busy ? '<div class="shim"></div>' : ''}${mid}
      <div class="t-tl">${chip(kind, label, true)}</div>
      <div class="t-bl hide-h"><span class="cap">${esc(g.prompt_text || '')}</span>
        <span class="tmeta">${esc(bits.join(' · '))}</span></div>
      <div class="t-act">
        ${done ? `<button class="gb fill" type="button" data-gopen="${g.job_id}">${ic('play', 13)}Open</button>` : ''}
        <button class="gb" type="button" data-del="${g.id}" aria-label="Remove from this list"
                title="Remove from this list">${ic('trash', 15)}</button>
      </div>
      <div class="pl"><i></i></div>
    </div></div>`;
}

async function refreshGenerations() {
  if (!ws || tab !== 'create') return;
  let d;
  try { d = await api('api/generations?' + q({ limit: GEN_PER, offset: genPage * GEN_PER })); }
  catch { return; }
  const last = Math.max(0, Math.ceil((d.total || 0) / GEN_PER) - 1);
  if (genPage > last) { genPage = last; return refreshGenerations(); }
  genBusy = d.generations.some(g => GEN_BUSY.includes(g.status));
  feedCount.gens = d.total || 0;
  feedCount.genWorking = d.generations.filter(g => GEN_BUSY.includes(g.status)).length;
  feedCount.genFailed = d.generations.filter(g => g.status === 'failed').length;
  drawShortPager($('gensPager'), genPage, d.total || 0, GEN_PER, 'gp');
  if (!d.generations.length) {
    setHtml($('gens'), `<div class="empty flat"><span class="empty-i">${ic('film', 22)}</span>`
      + '<b>Nothing generated here yet</b>Describe a reel in the composer and it shows up here.</div>');
  } else {
    // A clip playing under the pointer is left alone until the pointer leaves.
    const html = d.generations.map(genTile).join('');
    if ($('gens').querySelector('video')) gensPending = html;
    else { gensPending = null; setHtml($('gens'), html); }
  }
  paintFeed();
}

$('gens').addEventListener('click', async (e) => {
  const r = e.target.closest('[data-retry]');
  const d = e.target.closest('[data-del]');
  const o = e.target.closest('[data-gopen]');
  try {
    if (o) { openPreview(await api(`api/jobs/${o.dataset.gopen}`)); return; }
    if (r) { await api(`api/generations/${r.dataset.retry}/retry`, 'POST'); toast('Retrying', { kind: 'work' }); }
    else if (d) await api(`api/generations/${d.dataset.del}`, 'DELETE');
    else return;
    refreshGenerations();
  } catch (ex) { oops(ex); }
});

/* ---- hover to play: one video at a time, only while the pointer is on it ----
   Nothing plays on its own, nothing plays on a touch screen, and a list that
   the poll wants to redraw waits until the pointer leaves (onStop). */
function hoverPlay(container, sel, srcOf, onStop) {
  let timer = null, cur = null;
  const stop = () => {
    clearTimeout(timer);
    if (!cur) return;
    cur.classList.remove('playing');
    cur.querySelector('video.art')?.remove();
    cur = null;
    onStop?.();
  };
  container.addEventListener('mouseover', (e) => {
    if (!HOVER.matches) return;
    const t = e.target.closest(sel);
    if (t === cur || !t || !container.contains(t)) return;
    stop();
    cur = t;
    timer = setTimeout(() => {
      if (cur !== t || !t.isConnected) return;
      const v = document.createElement('video');
      v.className = 'art'; v.muted = true; v.loop = true; v.playsInline = true;
      v.preload = 'auto'; v.src = srcOf(t);
      v.addEventListener('playing', () => t.classList.add('playing'), { once: true });
      (t.querySelector('.poster') || t).appendChild(v);
      v.play().catch(() => {});
    }, 160);
  });
  container.addEventListener('mouseout', (e) => {
    if (cur && !cur.contains(e.relatedTarget)) stop();
  });
  return stop;
}
let gensPending = null;
hoverPlay($('gens'), '.tile[data-job]', (t) => `api/jobs/${t.dataset.job}/preview`,
          () => { if (gensPending != null) { setHtml($('gens'), gensPending); gensPending = null; } });

/* ════════════════════════════════ library ═══════════════════════════════ */

function setLibTab(t) {
  libTab = t;
  segOn($('libTabs'), 'l', libTab);
  $('libPhotos').hidden = libTab !== 'photos';
  $('libTexts').hidden  = libTab !== 'texts';
}
$('libTabs').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-l]'); if (!b) return;
  setLibTab(b.dataset.l);
  loadLibrary();
});
on('libUpload', 'click', () => {
  if (libTab === 'photos') $('photoPicker').click();
  else $('newBody').focus();
});
on('picCreate', 'click', () => setTab('images'));

/* Images and voice-overs live the same life — unused → used, or failed — so one
   shape drives both and the two lists cannot drift apart. `picked` is kept
   across pages on purpose: ticking twelve images then paging on to tick twelve
   more is the normal way to build a batch by hand. */
const LIB = {
  images: {
    url: 'api/library/photos', key: 'photos', per: 48,
    rows: [], total: 0, page: 0, status: '', counts: {}, picked: new Set(),
  },
  voiceovers: {
    url: 'api/library/voiceovers', key: 'voiceovers', per: 25,
    rows: [], total: 0, page: 0, status: '', counts: {}, picked: new Set(),
  },
};
const LIB_FILTERS = [['', 'All'], ['unused', 'Unused'], ['used', 'Used'], ['failed', 'Failed']];

async function loadLib(name) {
  const L = LIB[name];
  const d = await api(L.url + '?' + q({
    limit: L.per, offset: L.page * L.per, status: L.status, sort: 'old',
  }));
  L.rows = d[L.key] || [];
  L.total = d.total || 0;
  L.counts = d.counts || {};
  // Paging past the end (after a delete, or a filter change) strands you on an
  // empty page with no way back.
  const last = Math.max(0, Math.ceil(L.total / L.per) - 1);
  if (L.page > last) { L.page = last; return loadLib(name); }
  return d;
}

async function loadLibrary() {
  try {
    if (libTab === 'photos') { await loadLib('images'); drawImages(); }
    else { await loadLib('voiceovers'); drawVoiceovers(); }
  } catch (e) { oops(e); }
}

/* The Create-tab pickers want the whole list, unfiltered, and always have —
   kept separate from the paged library view so neither disturbs the other. */
async function loadTexts() { texts = (await api('api/library/voiceovers?' + q({ limit: 200 }))).voiceovers; }

/** A row of filter buttons with their counts, as a segmented control. */
function filterSeg(list, current, count) {
  return list.map(([k, label]) => {
    const on = k === current;
    return `<button type="button" role="tab" aria-selected="${on}" class="${on ? 'on' : ''}" data-k="${k}">${
      label}<span class="n num">${count(k)}</span></button>`;
  }).join('');
}

function drawLibFilters(name, el) {
  const L = LIB[name], c = L.counts || {};
  const n = (k) => (k === '' ? (c.total || 0) : (c[k] || 0));
  el.innerHTML = filterSeg(LIB_FILTERS, L.status, n);
}

function drawLibPager(name, el) {
  const L = LIB[name];
  drawShortPager(el, L.page, L.total, L.per, 'lp');
}

function paintLibSel(name, bar, cnt, clear) {
  const n = LIB[name].picked.size;
  $(bar).hidden = !n;
  $(cnt).textContent = n;
  $(clear).hidden = !n;
}

/* ---- images ---- */

function drawImages() {
  const L = LIB.images;
  $('cPhotos').textContent = L.counts.total || '';
  $('nPics').textContent = L.counts.total || '';
  drawLibFilters('images', $('imgFilters'));
  drawLibFilters('images', $('picFilters'));
  const gridHtml = L.rows.length ? L.rows.map(p => {
    const on = L.picked.has(p.id), name = escAttr(p.filename);
    return `<div class="tile ptile-lib${on ? ' sel' : ''}${p.status === 'failed' ? ' isfailed' : ''}"
         data-p="${escAttr(p.id)}" title="${name}">
      <div class="poster p45"><img class="art" loading="lazy" src="api/library/photos/${p.id}/file" alt="${name}">
        <span class="t-tl hover-only"><label class="chk"><input type="checkbox" ${on ? 'checked' : ''}
          aria-label="Select ${name}"><span class="bx">${ic('check', 13)}</span></label></span>
        <div class="t-tr">${libChip(p.status)}</div>
        <div class="t-bl hide-h"><b>${esc(p.filename)}</b><span class="tmeta num">${p.width}×${p.height}</span></div>
        <div class="t-act">
          <button class="gb fill" type="button" data-use="${escAttr(p.id)}">${ic('sparkles', 14)}Use in Create</button>
          <button class="gb" type="button" data-del="${escAttr(p.id)}" aria-label="Delete ${name}"
                  title="Delete">${ic('trash', 15)}</button>
        </div>
      </div></div>`;
  }).join('')
    : `<div class="empty"><span class="empty-i">${ic('image', 22)}</span><b>${
        L.status ? 'Nothing ' + L.status : 'No pictures yet'}</b>${
        L.status ? 'Try another filter.'
                 : 'Drop some above. Edit them here, or use one as the first frame of a reel.'}</div>`;
  // The same pictures appear under Reels (to pair) and under Images (to edit).
  // One pool, two doorways — an edited picture must be usable as a first frame.
  $('photoGrid').innerHTML = gridHtml;
  $('picGrid').innerHTML = gridHtml;
  drawLibPager('images', $('imgPager'));
  drawLibPager('images', $('picPager'));
  paintLibSel('images', 'imgSel', 'imgSelCnt', 'imgNone');
  paintLibSel('images', 'picSel', 'picSelCnt', 'picNone');
}

/** A picture from the library becomes the photo the composer starts from. */
function useInCreate(id) {
  const p = LIB.images.rows.find(x => x.id === id); if (!p) return;
  const pick = { id: p.id, filename: p.filename };
  setTab('create');
  if (genMode === 'long') { setLongPhoto(pick); saveLongDraft(); syncGo(); }
  else if (model && !model.supports_image) {
    toast(`${model.label} cannot start from a photo`, { body: 'Pick a model that does, then choose the photo again.' });
    return;
  } else { refPhoto = pick; paintRef(); }
  toast('Photo set in Create', { kind: 'ok', body: p.filename });
}

for (const gridId of ['photoGrid', 'picGrid'])
$(gridId).addEventListener('click', async (e) => {
  const del = e.target.closest('[data-del]');
  if (del) {
    if (!await ask({ title: 'Delete this image?', danger: true, yes: 'Delete',
                     why: 'It is removed from the server. Clips already generated from it are unaffected.' })) return;
    try {
      await api(`api/library/photos/${del.dataset.del}`, 'DELETE');
      LIB.images.picked.delete(del.dataset.del);
      await loadLibrary(); refreshPlan();
    } catch (ex) { oops(ex); }
    return;
  }
  const use = e.target.closest('[data-use]');
  if (use) { useInCreate(use.dataset.use); return; }
  // A click on the box's label is followed by one on the box itself; count one.
  if (e.target.closest('.chk') && e.target.tagName !== 'INPUT') return;
  const card = e.target.closest('[data-p]');
  if (!card) return;
  const id = card.dataset.p;
  const box = e.target.tagName === 'INPUT' ? e.target : null;
  const want = box ? box.checked : !LIB.images.picked.has(id);
  want ? LIB.images.picked.add(id) : LIB.images.picked.delete(id);
  card.classList.toggle('sel', want);
  const cb = card.querySelector('input[type=checkbox]'); if (cb) cb.checked = want;
  paintLibSel('images', 'imgSel', 'imgSelCnt', 'imgNone');
  paintLibSel('images', 'picSel', 'picSelCnt', 'picNone');
  refreshPlan();
});

/* ---- voice-overs ---- */

function drawVoiceovers() {
  const L = LIB.voiceovers;
  $('cTexts').textContent = L.counts.total || '';
  drawLibFilters('voiceovers', $('voFilters'));
  $('voList').innerHTML = L.rows.length ? L.rows.map(t => {
    const st = t.status || 'unused', on = L.picked.has(t.id);
    return `<div class="vrow vo${on ? ' sel' : ''}${st === 'failed' ? ' isfailed' : ''}" data-v="${escAttr(t.id)}">
      <label class="chk flat"><input type="checkbox" ${on ? 'checked' : ''}
             aria-label="Select this voice-over"><span class="bx">${ic('check', 13)}</span></label>
      <div class="vb">
        <div class="vt">${esc(t.body)}</div>
        <div class="vm num">${t.last_error
          ? `<span class="e">${esc(t.last_error)}</span>`
          : `${t.body.length} characters`}</div>
      </div>
      <div class="va">
        ${libChip(st)}
        <button class="ib sm" type="button" data-edit="${escAttr(t.id)}" aria-label="Edit this voice-over"
                title="Edit">${ic('pencil', 15)}</button>
        <button class="ib sm bad" type="button" data-del="${escAttr(t.id)}" aria-label="Delete this voice-over"
                title="Delete">${ic('trash', 15)}</button>
      </div></div>`;
  }).join('')
    : `<div class="empty flat"><span class="empty-i">${ic('mic', 22)}</span><b>${
        L.status ? 'Nothing ' + L.status : 'No voice-overs yet'}</b>${
        L.status ? 'Try another filter.'
                 : 'Add the lines you want spoken above. Each one becomes a clip.'}</div>`;
  drawLibPager('voiceovers', $('voPager'));
  paintLibSel('voiceovers', 'voSel', 'voSelCnt', 'voNone');
}

$('addText').addEventListener('click', async () => {
  const body = $('newBody').value.trim();
  if (!body) { $('newBody').focus(); return; }
  try {
    // `split` lets one paste become forty entries, which is how a script
    // actually arrives.
    const r = await api('api/library/voiceovers', 'POST',
      { workspace_id: ws, body, split: true });
    $('newBody').value = '';
    LIB.voiceovers.page = 0;
    await loadLibrary(); refreshPlan();
    toast(`${r.added} voice-over${r.added === 1 ? '' : 's'} added`, { kind: 'ok' });
  } catch (e) { oops(e); }
});

$('voList').addEventListener('click', async (e) => {
  const ed = e.target.closest('[data-edit]');
  const del = e.target.closest('[data-del]');
  const box = e.target.closest('input[type=checkbox]');
  const L = LIB.voiceovers;
  try {
    if (ed) {
      const t = L.rows.find(x => x.id === ed.dataset.edit);
      const body = await ask({ title: 'Edit voice-over', value: t.body, multiline: true,
                               yes: 'Save', why: '⌘/Ctrl + Enter saves.' });
      if (body === null || !body.trim()) return;
      await api(`api/library/voiceovers/${t.id}`, 'PATCH', { body });
      await loadLibrary();
      toast('Saved', { kind: 'ok' });
    } else if (del) {
      if (!await ask({ title: 'Delete this voice-over?', danger: true, yes: 'Delete' })) return;
      await api(`api/library/voiceovers/${del.dataset.del}`, 'DELETE');
      L.picked.delete(del.dataset.del);
      await loadLibrary(); refreshPlan();
    } else if (box) {
      const id = box.closest('[data-v]').dataset.v;
      box.checked ? L.picked.add(id) : L.picked.delete(id);
      box.closest('.vo').classList.toggle('sel', box.checked);
      paintLibSel('voiceovers', 'voSel', 'voSelCnt', 'voNone');
      refreshPlan();
    }
  } catch (ex) { oops(ex); }
});

/* ---- the bits both libraries share ---- */

/** ids can outgrow a URL, so bulk work goes out in chunks. 100 ids is ~1.8 KB
    of query string; two thousand in one go is not a URL any proxy will take. */
async function inChunks(list, size, fn) {
  let n = 0;
  for (let i = 0; i < list.length; i += size) n += await fn(list.slice(i, i + size)) || 0;
  return n;
}

function wireLibrary(name, ids) {
  const L = LIB[name];
  const redraw = () => (name === 'images' ? drawImages() : drawVoiceovers());

  if (ids.selectAll) on(ids.selectAll, 'click', async () => {
    // Everything the current filter matches, not just what is on screen.
    const route = name === 'images' ? 'photos' : 'voiceovers';
    try {
      const d = await api(`api/library/${route}/ids?` + q({ status: L.status }));
      d.ids.forEach(i => L.picked.add(i));
      redraw(); refreshPlan(); paintImgSource();
      toast(`${d.ids.length} selected`, {
        body: L.status ? `Everything marked ${L.status}.` : 'Everything in this library.' });
    } catch (e) { oops(e); }
  });

  on(ids.filters, 'click', (e) => {
    const b = e.target.closest('button[data-k]'); if (!b) return;
    L.status = b.dataset.k; L.page = 0;
    loadLibrary();
  });
  on(ids.pager, 'click', (e) => {
    const b = e.target.closest('[data-lp]'); if (!b || b.disabled) return;
    L.page = Math.max(0, Number(b.dataset.lp));
    loadLibrary();
  });
  on(ids.all, 'click', () => {
    L.rows.forEach(r => L.picked.add(r.id));
    redraw(); refreshPlan();
  });
  on(ids.none, 'click', () => {
    L.picked.clear(); redraw(); refreshPlan();
  });
  on(ids.reset, 'click', async () => {
    try {
      const route = name === 'images' ? 'photos' : 'voiceovers';
      const n = await inChunks([...L.picked], 200, async (chunk) => {
        const r = await api(`api/library/${route}/reset`, 'POST',
                            { workspace_id: ws, ids: chunk });
        return r.reset || 0;
      });
      L.picked.clear();
      await loadLibrary(); refreshPlan(); paintImgSource();
      toast(`${n} marked unused`, { body: 'They can be paired again.', kind: 'ok' });
    } catch (e) { oops(e); }
  });
  on(ids.del, 'click', async () => {
    const n = L.picked.size;
    if (!await ask({ title: `Remove ${n} ${name === 'images' ? 'image' : 'voice-over'}${n === 1 ? '' : 's'}?`,
                     danger: true, yes: 'Remove',
                     why: 'They are deleted from the server. This cannot be undone.' })) return;
    try {
      const gone = await inChunks([...L.picked], 100, async (chunk) => {
        const r = await api(`${L.url}?` + q({ ids: chunk.join(',') }), 'DELETE');
        return r.deleted || 0;
      });
      L.picked.clear();
      await loadLibrary(); refreshPlan(); paintImgSource();
      toast(`${gone} removed`, { kind: 'ok' });
    } catch (e) { oops(e); }
  });
}

wireLibrary('images', { filters: 'imgFilters', pager: 'imgPager', all: 'imgAll',
                        selectAll: 'imgAllEverything', none: 'imgNone',
                        reset: 'imgReset', del: 'imgDel' });
wireLibrary('images', { filters: 'picFilters', pager: 'picPager', all: 'picAll',
                        selectAll: 'picAllEverything', none: 'picNone',
                        reset: 'picReset', del: 'picDel' });
wireLibrary('voiceovers', { filters: 'voFilters', pager: 'voPager', all: 'voAll',
                            selectAll: 'voAllEverything', none: 'voNone',
                            reset: 'voReset', del: 'voDel' });

/* ═════════════════════════════════ picker ═══════════════════════════════ */

let pickHandler = null;
function openPicker(title, html, onPick, why = '') {
  $('pickTitle').textContent = title;
  $('pickWhy').textContent = why;
  $('pickWhy').hidden = !why;
  $('pickBody').innerHTML = html;
  pickHandler = onPick;
  openModal('pickModal');
}
$('pickBody').addEventListener('click', (e) => {
  if (pickHandler && pickHandler(e.target)) { pickHandler = null; closeModal('pickModal'); }
});
$('pickCancel').addEventListener('click', () => { pickHandler = null; closeModal('pickModal'); });

/* Choosing a photo from the library: newest first, sixty at a time, with a
   search by name. A workspace runs to hundreds of photos, and the one wanted is
   nearly always the one just uploaded or just made in Images. This used to ask
   for the oldest two hundred, so in a big library the newest never showed. */
const PICK_PER = 60, PICK_FRESH = 24 * 3600;
async function choosePhoto(title, onChosen, why = '') {
  let list = [], total = 0, query = '', seq = 0;
  const page = async (offset) => {
    const mine = ++seq;
    const r = await api('api/library/photos?' + q({ sort: 'new', limit: PICK_PER, offset, q: query }));
    return mine === seq ? r : null;           // a newer search has already answered
  };
  const draw = () => {
    const now = Date.now() / 1000;
    const grid = $('pickBody').querySelector('.photos');
    if (!grid) return;
    grid.innerHTML = list.map(p => `
       <button class="ptile" type="button" data-p="${escAttr(p.id)}" title="${escAttr(p.filename)}">
         <span class="poster"><img class="art" loading="lazy" src="api/library/photos/${encodeURIComponent(p.id)}/file"
           alt="${escAttr(p.filename)}"></span>
         ${now - (p.created_at || 0) < PICK_FRESH ? '<span class="newb">New</span>' : ''}
         <span class="pn">${esc(p.filename)}</span></button>`).join('');
    $('pickEmpty').hidden = list.length > 0;
    const more = $('pickMore');
    more.hidden = list.length >= total;
    more.innerHTML = `${ic('chevron_down', 14)}Show ${Math.min(PICK_PER, total - list.length)} older`;
    $('pickCount').textContent = query ? `${total} match${total === 1 ? '' : 'es'}`
                                       : `${total} photo${total === 1 ? '' : 's'} · newest first`;
  };
  try {
    const r = await page(0);
    list = r.photos; total = r.total;
  } catch (e) { return oops(e); }
  if (!total) {
    toast('No photos in this workspace yet',
          { body: 'Add one under Library or Pictures, or make one in Create & edit.' });
    return;
  }
  openPicker(title,
    `<div class="pickbar">
       <div class="search">${ic('search', 16, 's-i')}
         <input type="search" class="inp" id="pickSearch" placeholder="Search by name"
                aria-label="Search photos by name" autocomplete="off"></div>
       <span class="mut num" id="pickCount"></span></div>
     <div class="photos"></div>
     <p class="mut" id="pickEmpty" hidden>No photo has that in its name.</p>
     <div class="pickmore"><button class="btn btn-sec btn-sm" id="pickMore" type="button" hidden></button></div>`,
    (el) => {
      if (el.closest('#pickMore')) {
        page(list.length).then(r => { if (r) { list = list.concat(r.photos); total = r.total; draw(); } })
                         .catch(oops);
        return false;
      }
      const c = el.closest('[data-p]'); if (!c) return false;
      const p = list.find(x => x.id === c.dataset.p); if (!p) return false;
      onChosen(p);
      return true;
    }, why);
  draw();
  let timer = null;
  $('pickSearch').addEventListener('input', (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      query = e.target.value.trim();
      page(0).then(r => { if (r) { list = r.photos; total = r.total; draw(); } }).catch(oops);
    }, 250);
  });
  setTimeout(() => $('pickSearch')?.focus(), 40);
}

/* ══════════════════════════════════ reels ═══════════════════════════════ */

const POOL = 3;   // one request per file; Cloudflare refuses any single one over 100 MB

async function send(files) {
  const list = Array.from(files || []);
  if (!list.length || !ws) return;
  const target = ws, targetName = wsName;
  uploading = true; $('up').classList.add('on');
  let done = 0, sent = 0, stop = false;
  const total = list.length, bytes = list.reduce((n, f) => n + f.size, 0);
  const problems = [];
  const paint = () => {
    $('upBar').style.width = (done / total * 100) + '%';
    $('upTxt').firstElementChild.textContent = `Uploading ${done} of ${total}`;
    $('upTxt').lastElementChild.textContent = `${fmtBytes(sent)} of ${fmtBytes(bytes)}`;
  };
  paint();
  let cursor = 0;
  async function worker() {
    while (cursor < list.length && !stop) {
      const file = list[cursor++];
      const fd = new FormData();
      fd.append('files', file); fd.append('workspace_id', target);
      try {
        const r = await fetch('api/jobs', { method: 'POST', body: fd });
        if (r.status === 401) { stop = true; location.href = 'login'; return; }
        const body = await r.json().catch(() => ({}));
        if (r.status === 413) problems.push(`${file.name}: too large at ${fmtBytes(file.size)}`);
        else if (!r.ok) problems.push(`${file.name}: ${Array.isArray(body.detail)
          ? body.detail.map(x => x.reason).join('; ') : (body.detail?.error || body.detail || r.statusText)}`);
        else if (body.rejected?.length) problems.push(...body.rejected.map(x => `${x.filename}: ${x.reason}`));
      } catch (e) { problems.push(`${file.name}: ${e.message}`); }
      done++; sent += file.size; paint();
    }
  }
  await Promise.all(Array.from({ length: Math.min(POOL, list.length) }, worker));
  uploading = false; $('up').classList.remove('on');
  if (stop) return;

  const ok = total - problems.length;
  // New clips sort to the front, so send them to where they will be visible.
  if (ws === target) { page = 0; refreshClips(); }
  if (ok) toast(`${ok} clip${ok === 1 ? '' : 's'} uploaded`,
                { body: ws === target ? '' : `into “${targetName}”`, kind: 'ok' });
  if (problems.length) {
    toast(`${problems.length} not accepted`, { kind: 'bad',
      body: problems.slice(0, 6).join('\n')
            + (problems.length > 6 ? `\n…and ${problems.length - 6} more` : '') });
  }
}

function drawStats(s) {
  const cells = [
    ['',    s.total || 0,            'clips'],
    ['on',  s.busy || 0,             s.eta_seconds ? `working · ~${fmtDur(s.eta_seconds)} left` : 'working'],
    ['rdy', s.pending_download || 0, 'ready to download'],
    ['bad', s.failed || 0,           'failed'],
    ['',    fmtBytes(s.out_bytes),   'rendered'],
    ['',    s.avg_render ? `${s.avg_render.toFixed(0)}s` : '—', 'avg render time'],
  ];
  setHtml($('stats'), cells.map(([c, v, l]) =>
    `<div class="stat${c ? ' ' + c : ''}"><b class="num">${esc(String(v))}</b><span>${esc(l)}</span></div>`).join(''));
}

function drawFilters(s) {
  const n = { '': s.total || 0, busy: s.busy || 0, ready: s.pending_download || 0,
              done: s.done || 0, failed: s.failed || 0 };
  setHtml($('filters'), filterSeg(FILTERS, filter, (k) => n[k]));
}
$('filters').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-k]'); if (!b) return;
  filter = b.dataset.k; page = 0; lastRow = null; refreshClips();
});

/* ---- sort ---- */
function drawSort() {
  const cur = SORTS.find(x => x[0] === sort) || SORTS[0];
  $('sortMenu').querySelector('.pop').innerHTML = '<div class="pop-hd">Sort by</div>'
    + SORTS.map(([k, l]) => `<button class="pop-i" type="button" role="menuitemradio" aria-checked="${k === sort}"
        data-s="${k}">${l}${k === sort ? `<span class="ck">${ic('check', 15)}</span>` : ''}</button>`).join('');
  $('sortBtn').innerHTML = `${esc(cur[1])}${ic('chevron_down', 14)}`;
  $('sortBtn').setAttribute('aria-label', `Sort by: ${cur[1]}`);
}
drawSort();
menuToggle('sortBtn', 'sortMenu');
$('sortMenu').addEventListener('click', (e) => {
  const b = e.target.closest('[data-s]'); if (!b) return;
  sort = b.dataset.s; page = 0; lastRow = null;
  closeMenus(); drawSort(); $('sortBtn').focus();
  refreshClips();
});

/* ---- search ---- */
let qTimer = null;
$('q').addEventListener('input', () => {
  $('qClr').hidden = !$('q').value;
  clearTimeout(qTimer);
  qTimer = setTimeout(() => { query = $('q').value.trim(); page = 0; refreshClips(); }, 220);
});
$('q').addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { e.stopPropagation(); $('q').value = ''; $('q').blur();
                            $('qClr').hidden = true; query = ''; page = 0; refreshClips(); }
});
$('qClr').addEventListener('click', () => {
  $('q').value = ''; $('qClr').hidden = true; query = ''; page = 0; refreshClips(); $('q').focus();
});

/* ---- selection ---- */
function paintSel() {
  const n = picked.size;
  $('selbar').hidden = !n;
  $('toolbar').hidden = !!n;
  $('selCnt').textContent = n;
  const ready = jobsOnPage.filter(j => j.status === 'done' && picked.has(j.id)).length;
  $('selZip').classList.toggle('off', !ready);
  $('selZip').setAttribute('aria-disabled', String(!ready));
  $('list').classList.toggle('picking', n > 0 && !!jobsOnPage.length);
}
$('selNone').addEventListener('click', () => { picked.clear(); paintSel(); drawList(); });
$('selAll').addEventListener('click', () => {
  jobsOnPage.forEach(j => picked.add(j.id)); paintSel(); drawList();
});
$('selZip').addEventListener('click', (e) => {
  e.preventDefault();
  const ids = [...picked].join(',');
  if (!ids) return;
  // A plain navigation, so the browser's own download manager takes it.
  location.href = 'api/download.zip?' + q({ ids });
  toast('Building your zip', { body: 'It will start downloading once it is packed.', kind: 'work' });
  nudge();
});
$('selDel').addEventListener('click', async () => {
  const n = picked.size;
  if (!await ask({ title: `Remove ${n} clip${n === 1 ? '' : 's'}?`, danger: true, yes: 'Remove',
                   why: 'The files are deleted from the server. This cannot be undone.' })) return;
  try {
    const r = await api('api/jobs?' + q({ ids: [...picked].join(',') }), 'DELETE');
    picked.clear(); paintSel(); page = 0; refreshClips();
    toast(`${r.deleted} removed`, { kind: 'ok' });
  } catch (e) { oops(e); }
});

/* What a clip is doing, as a person would say it: [chip kind, icon, words]. */
const JOB_STATE = {
  uploading:     ['working', 'loader', 'Uploading'],
  preparing:     ['working', 'loader', 'Preparing'],
  queued:        ['queued',  'clock',  'Waiting to transcribe'],
  transcribing:  ['working', 'loader', 'Transcribing'],
  queued_render: ['queued',  'clock',  'Waiting to render'],
  rendering:     ['working', 'loader', 'Rendering'],
  combining:     ['working', 'loader', 'Joining clips'],
  editing:       ['working', 'loader', 'Cutting'],
};

function jobKind(j) {
  return j.status === 'done' ? 'ready' : j.status === 'failed' ? 'failed'
       : (JOB_STATE[j.status] || ['neutral'])[0];
}
const jobLabel = (j) => j.status === 'done' ? (j.downloaded_at ? 'Downloaded' : 'Ready')
                                            : cap1(LABEL[j.status] || j.status);
function jobBits(j, withDur) {
  const bits = [];
  if (withDur && j.longreel_id) bits.push('long reel');
  if (withDur && j.duration) bits.push(`${j.duration.toFixed(1)}s`);
  if (j.width) bits.push(`${j.width}×${j.height}`);
  if (j.caption_count) bits.push(`${j.caption_count} captions`);
  if (j.edited_at) bits.push('edited');
  if (j.out_bytes) bits.push(fmtBytes(j.out_bytes));
  return bits.join(' · ');
}

/** The actions a clip offers, as tile buttons or as row buttons. Editable
    whenever the words that built it were kept — including a clip that failed to
    render, where correcting the transcript is the repair. Once a clip is
    collected it stops being a way to collect it: that is what dimming it says. */
function clipActs(j, tile) {
  const busy = BUSY.includes(j.status), done = j.status === 'done', name = escAttr(j.filename);
  const a = [];
  if (j.has_words && !busy) a.push(tile
    ? `<button class="gb" type="button" data-act="edit" aria-label="Edit captions of ${name}" title="Edit captions">${ic('pencil', 14)}</button>`
    : `<button class="ib" type="button" data-act="edit" aria-label="Edit captions of ${name}" title="Edit captions">${ic('pencil', 16)}</button>`);
  if (done) {
    a.push(tile
      ? `<button class="gb" type="button" data-act="pv" aria-label="Preview ${name}" title="Preview">${ic('play', 14)}</button>`
      : `<button class="ib" type="button" data-act="pv" aria-label="Preview ${name}" title="Preview">${ic('play', 16)}</button>`);
    if (j.downloaded_at) a.push(tile
      ? `<span class="gb fill got">${ic('check', 14)}Got it</span>`
      : `<span class="got">${ic('check', 14)}Got it</span>`);
    else a.push(`<a class="${tile ? 'gb pri fill' : 'btn btn-pri btn-sm'}" data-act="dl" href="api/jobs/${j.id}/download"
      download>${ic('download', 14)}Download</a>`);
  }
  return a.join('');
}

function clipTile(j, i) {
  const st = JOB_STATE[j.status], busy = BUSY.includes(j.status), done = j.status === 'done';
  const on = picked.has(j.id), name = escAttr(j.filename);
  const art = j.has_poster
    ? `<img class="art" src="api/jobs/${j.id}/poster" alt="" loading="lazy">`
    : `<div class="art ph-art">${ic('film', 22)}</div>`;
  let mid = '';
  if (j.status === 'failed') mid = `<div class="t-ctr fail">${ic('x_circle', 24)}<span class="errt">Failed</span></div>`;
  else if (st) mid = `<div class="t-ctr">${ic(st[1], 24, st[1] === 'loader' ? 'spin' : '')}
      <span style="font-size:12.5px;font-weight:600">${st[2]}</span>
      ${j.created_at ? `<span class="tclock num">${clock(Date.now() / 1000 - j.created_at)}</span>` : ''}</div>`;
  const acts = clipActs(j, true);
  return `<article class="tile${on ? ' sel' : ''}${j.downloaded_at ? ' dim' : ''}" data-j="${j.id}" data-i="${i}"
      ${done ? `data-job="${j.id}"` : ''} ${j.duration ? `style="--pd:${j.duration.toFixed(2)}s"` : ''}>
    <div class="poster">${art}${busy ? '<div class="shim"></div>' : ''}${mid}
      <div class="t-tl hover-only"><label class="chk"><input type="checkbox" ${on ? 'checked' : ''}
        aria-label="Select ${name}"><span class="bx">${ic('check', 13)}</span></label></div>
      <div class="t-tr">${chip(jobKind(j), jobLabel(j), true)}</div>
      <div class="t-bl${acts ? ' hide-h' : ''}" style="flex-direction:row;align-items:flex-end">
        ${j.longreel_id ? `<span class="chip sm k-neutral" style="background:rgba(255,255,255,.92)">${ic('film', 12)}Long reel</span>` : ''}
        <span class="spacer"></span>
        ${j.duration ? `<span class="tmeta num tag-dark">${clock(j.duration)}</span>` : ''}</div>
      ${acts ? `<div class="t-act">${acts}</div>` : ''}
      <div class="pl"><i></i></div>
    </div>
    <div class="tbody"><div style="min-width:0;flex:1">
        <span class="nm" title="${name}">${esc(j.filename)}</span>
        ${j.error ? `<span class="er">${esc(j.error)}</span>` : `<span class="mt num">${esc(jobBits(j, false))}</span>`}</div>
      <button class="ib sm hover-only" type="button" data-act="rm" aria-label="Remove ${name}" title="Remove">${ic('x', 14)}</button>
    </div></article>`;
}

function clipRow(j, i) {
  const on = picked.has(j.id), name = escAttr(j.filename);
  return `<div class="lrow${on ? ' sel' : ''}${j.downloaded_at ? ' dim' : ''}" data-j="${j.id}" data-i="${i}">
    <label class="chk flat"><input type="checkbox" ${on ? 'checked' : ''} aria-label="Select ${name}"><span
      class="bx">${ic('check', 13)}</span></label>
    <span class="lthumb">${j.has_poster ? `<img src="api/jobs/${j.id}/poster" alt="" loading="lazy">` : ic('film', 16)}</span>
    <div class="linfo" style="min-width:0"><div class="lnm" title="${name}">${esc(j.filename)}</div>
      ${j.error ? `<div class="ler">${esc(j.error)}</div>` : `<div class="mono mut num">${esc(jobBits(j, true))}</div>`}</div>
    <div class="lmeta">${chip(jobKind(j), jobLabel(j))}</div>
    <div class="lact">${clipActs(j, false)}
      <button class="ib bad" type="button" data-act="rm" aria-label="Remove ${name}" title="Remove">${ic('x', 16)}</button></div>
  </div>`;
}

/** Tick one clip, or with Shift the run between here and the last one touched —
    the single most useful thing in any list of 300. */
function selectClip(idx, want, shift) {
  if (shift && lastRow !== null) {
    const [a, b] = [Math.min(lastRow, idx), Math.max(lastRow, idx)];
    for (let i = a; i <= b; i++) {
      const id = jobsOnPage[i]?.id; if (!id) continue;
      want ? picked.add(id) : picked.delete(id);
    }
  } else {
    const id = jobsOnPage[idx]?.id; if (!id) return;
    want ? picked.add(id) : picked.delete(id);
  }
  lastRow = idx;
  paintSel();
  drawList();
}

async function removeClip(j) {
  if (!await ask({ title: 'Remove this clip?', why: j.filename, danger: true, yes: 'Remove' })) return;
  try { await api('api/jobs/' + j.id, 'DELETE'); picked.delete(j.id); paintSel(); refreshClips(); }
  catch (e) { oops(e); }
}

$('list').addEventListener('click', (e) => {
  const host = e.target.closest('[data-j]'); if (!host) return;
  const idx = Number(host.dataset.i), j = jobsOnPage[idx];
  if (!j || j.id !== host.dataset.j) return;
  const box = e.target.closest('input[type=checkbox]');
  if (box) { selectClip(idx, box.checked, e.shiftKey); return; }
  const act = e.target.closest('[data-act]')?.dataset.act;
  if (act === 'edit') openCapEditor(j);
  else if (act === 'pv') openPreview(j);
  else if (act === 'dl') setTimeout(refreshClips, 900);    // the link downloads by itself
  else if (act === 'rm') removeClip(j);
  else if (!act && e.target.closest('.poster, .lthumb')) {
    // The picture itself: while choosing it ticks the box, otherwise a
    // finished clip opens.
    if (picked.size) selectClip(idx, !picked.has(j.id), e.shiftKey);
    else if (j.status === 'done') openPreview(j);
  }
});
const stopClipHover = hoverPlay($('list'), '.tile[data-job]', (t) => `api/jobs/${t.dataset.job}/preview`,
                                () => { if (listPending) drawList(); });

function drawPager(total) {
  const pages = Math.ceil(total / PER_PAGE), p = $('pager');
  if (pages <= 1) { setHtml(p, ''); return; }
  const want = new Set([0, pages - 1, page, page - 1, page + 1]);
  if (page <= 2) [1, 2, 3].forEach(i => want.add(i));
  if (page >= pages - 3) [pages - 2, pages - 3, pages - 4].forEach(i => want.add(i));
  const nums = [...want].filter(i => i >= 0 && i < pages).sort((a, b) => a - b);
  let html = `<button type="button" data-p="${page - 1}" ${page === 0 ? 'disabled' : ''}
    aria-label="Previous page">${ic('chevron_left')}</button>`, last = -1;
  for (const i of nums) {
    if (i - last > 1) html += '<span class="gap" aria-hidden="true">…</span>';
    html += `<button type="button" data-p="${i}" aria-label="Page ${i + 1}"${
      i === page ? ' class="on" aria-current="page"' : ''}>${i + 1}</button>`;
    last = i;
  }
  html += `<button type="button" data-p="${page + 1}" ${page >= pages - 1 ? 'disabled' : ''}
    aria-label="Next page">${ic('chevron_right')}</button>`;
  setHtml(p, html);
}

/* Grid or list. A phone always gets the list, which it draws as cards. */
const PHONE = matchMedia('(max-width: 640px)');
let clipView = localStorage.getItem('captions.clipview') === 'list' ? 'list' : 'grid';
const listMode = () => clipView === 'list' || PHONE.matches;
function paintView() { segOn($('viewSeg'), 'view', clipView); }
on('viewSeg', 'click', (e) => {
  const b = e.target.closest('[data-view]'); if (!b) return;
  clipView = b.dataset.view;
  try { localStorage.setItem('captions.clipview', clipView); } catch { /* private mode */ }
  paintView(); drawList();
});
PHONE.addEventListener('change', () => { if (ws && tab === 'reels') drawList(); });
paintView();

let listData = { jobs: [], total: 0, offset: 0 }, listPending = false;

function drawList() {
  const list = $('list'), data = listData;
  // Never pull a clip out from under the pointer while it plays: the poll
  // waits, and the list catches up the moment the pointer leaves.
  if (list.querySelector('video')) { listPending = true; return; }
  listPending = false;
  jobsOnPage = data.jobs;
  if (!data.jobs.length) {
    list.className = '';
    setHtml(list, `<div class="empty"><span class="empty-i">${ic(query ? 'search' : 'film', 22)}</span><b>${
      query ? 'No matches' : 'Nothing here'}</b>${
      query ? `Nothing in this workspace matches “${esc(query)}”.`
            : filter ? 'Nothing in this view. Try All.'
                     : 'Drop clips above, or make one in Create.'}</div>`);
    setHtml($('pager'), ''); $('foot').textContent = '';
    return;
  }
  const asList = listMode();
  list.className = (asList ? 'panel clist' : 'cgrid') + (picked.size ? ' picking' : '');
  // Keep the keyboard where it was across a redraw: same clip, same control.
  const a = document.activeElement;
  const host = a && list.contains(a) ? a.closest('[data-j]') : null;
  const key = host && (a.matches('input') ? 'input' : a.dataset.act ? `[data-act="${a.dataset.act}"]` : null);
  if (setHtml(list, data.jobs.map((j, i) => asList ? clipRow(j, i) : clipTile(j, i)).join('')) && key)
    list.querySelector(`[data-j="${CSS.escape(host.dataset.j)}"] ${key}`)?.focus();
  drawPager(data.total);
  const from = data.offset + 1, to = data.offset + data.jobs.length;
  $('foot').textContent = data.total > PER_PAGE
    ? `${from}–${to} of ${data.total}` : `${data.total} clip${data.total === 1 ? '' : 's'}`;
}

function skeleton() {
  const list = $('list'), asList = listMode();
  list.className = asList ? 'panel clist' : 'cgrid';
  lastHtml.delete(list);
  list.innerHTML = asList
    ? Array.from({ length: 6 }, () => `<div class="lrow" aria-hidden="true"><span></span>
        <span class="lthumb skel"></span>
        <div class="linfo"><div class="skel" style="height:12px;width:44%"></div>
          <div class="skel" style="height:9px;width:26%;margin-top:7px"></div></div>
        <div class="lmeta"><div class="skel" style="height:22px;width:84px"></div></div><span></span></div>`).join('')
    : Array.from({ length: 12 }, () => `<div class="tile" aria-hidden="true"><div class="poster skel" style="border-radius:0"></div>
        <div class="tbody"><div style="flex:1"><div class="skel" style="height:12px;width:70%"></div>
          <div class="skel" style="height:9px;width:45%;margin-top:7px"></div></div></div></div>`).join('');
}

async function refreshClips(showSkeleton = false) {
  if (!ws || tab !== 'reels') return;
  if (showSkeleton) skeleton();
  try {
    const [s, j] = await Promise.all([
      api('api/stats?' + q()),
      api('api/jobs?' + q({ limit: PER_PAGE, offset: page * PER_PAGE,
                            status: filter, q: query, sort })),
    ]);
    stats = s;
    // Deleting or filtering can strand you past the end. Walk back rather than
    // showing an empty page with a pager that no longer reaches it.
    const lastPage = Math.max(0, Math.ceil(j.total / PER_PAGE) - 1);
    if (page > lastPage && j.total > 0) { page = lastPage; return refreshClips(); }

    listData = j;
    drawStats(s); drawFilters(s); paintRail();
    drawList(); paintSel();

    const all = s.done || 0, fresh = s.pending_download || 0;
    const z = $('zip'), zn = $('zipNew');
    setHtml(z, `${ic('download', 14)}${!all ? 'Download all'
      : fresh ? `Download all <span class="num">(${all})</span>`
              : `Download all again <span class="num">(${all})</span>`}`);
    z.dataset.all = String(all); z.dataset.fresh = String(fresh);
    z.href = 'api/download.zip?' + q({ scope: 'all' });
    z.classList.toggle('off', !all);
    z.setAttribute('aria-disabled', String(!all));

    $('mClipsSub').textContent = [s.busy ? `${s.busy} working` : '',
      fresh ? `${fresh} ready to download` : '', s.failed ? `${s.failed} failed` : '']
      .filter(Boolean).join(' · ') || `${s.total || 0} clip${s.total === 1 ? '' : 's'}`;
    zn.hidden = !(fresh && fresh < all);
    setHtml(zn, `${ic('download', 14)}New only <span class="num">(${fresh})</span>`);
    zn.href = 'api/download.zip?' + q({ scope: 'new' });
    paintMobileFab();
  } catch (e) {
    if (String(e.message).includes('workspace')) { await loadWorkspaces(); showWorkspaces(); }
  }
}

/* ---- upload wiring ---- */
$('drop').addEventListener('click', () => $('picker').click());
$('picker').addEventListener('change', () => { send($('picker').files); $('picker').value = ''; });
['dragenter','dragover'].forEach(e => $('drop').addEventListener(e, (ev) => {
  ev.preventDefault(); $('drop').classList.add('over'); }));
['dragleave','drop'].forEach(e => $('drop').addEventListener(e, (ev) => {
  ev.preventDefault(); $('drop').classList.remove('over'); }));
$('drop').addEventListener('drop', (ev) => { if (ev.dataTransfer.files.length) send(ev.dataTransfer.files); });

on('picDrop', 'click', () => $('picPicker').click());
on('picPicker', 'change', () => { sendPhotos($('picPicker').files); $('picPicker').value = ''; });
['dragenter','dragover'].forEach(e => on('picDrop', e, (ev) => {
  ev.preventDefault(); $('picDrop').classList.add('over'); }));
['dragleave','drop'].forEach(e => on('picDrop', e, (ev) => {
  ev.preventDefault(); $('picDrop').classList.remove('over'); }));
on('picDrop', 'drop', (ev) => { if (ev.dataTransfer.files.length) sendPhotos(ev.dataTransfer.files); });

$('photoDrop').addEventListener('click', () => $('photoPicker').click());
$('photoPicker').addEventListener('change', () => { sendPhotos($('photoPicker').files); $('photoPicker').value = ''; });
['dragenter','dragover'].forEach(e => $('photoDrop').addEventListener(e, (ev) => {
  ev.preventDefault(); $('photoDrop').classList.add('over'); }));
['dragleave','drop'].forEach(e => $('photoDrop').addEventListener(e, (ev) => {
  ev.preventDefault(); $('photoDrop').classList.remove('over'); }));
$('photoDrop').addEventListener('drop', (ev) => { if (ev.dataTransfer.files.length) sendPhotos(ev.dataTransfer.files); });

// Dropping a file anywhere else must not navigate the browser away from the app.
window.addEventListener('dragover', (e) => e.preventDefault());
window.addEventListener('drop', (e) => e.preventDefault());

async function sendPhotos(files) {
  const list = Array.from(files || []); if (!list.length) return;
  const problems = [];
  for (const f of list) {
    const fd = new FormData();
    fd.append('files', f); fd.append('workspace_id', ws);
    try {
      const r = await fetch('api/library/photos', { method: 'POST', body: fd });
      if (r.status === 401) { location.href = 'login'; return; }
      const b = await r.json().catch(() => ({}));
      if (!r.ok) problems.push(`${f.name}: ${Array.isArray(b.detail)
        ? b.detail.map(x => x.reason).join('; ') : (b.detail?.error || b.detail || r.statusText)}`);
      else if (b.rejected?.length) problems.push(...b.rejected.map(x => `${x.filename}: ${x.reason}`));
    } catch (e) { problems.push(`${f.name}: ${e.message}`); }
  }
  await loadLibrary();
  const ok = list.length - problems.length;
  if (ok) toast(`${ok} photo${ok === 1 ? '' : 's'} added`, { kind: 'ok' });
  if (problems.length) toast(`${problems.length} not accepted`,
    { body: problems.slice(0, 6).join('\n'), kind: 'bad' });
}

$('pager').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-p]'); if (!b || b.disabled) return;
  page = Number(b.dataset.p);
  lastRow = null;
  window.scrollTo({ top: 0, behavior: REDUCED.matches ? 'auto' : 'smooth' });
  refreshClips(true);
});

/* ---- bulk remove ---- */
$$('#rmMenu [data-scope]').forEach(b => b.addEventListener('click', async () => {
  const scope = b.dataset.scope;
  const n = { all: stats.total, failed: stats.failed, done: stats.done,
              downloaded: (stats.done || 0) - (stats.pending_download || 0) }[scope];
  const what = { downloaded: 'clips you have already downloaded', done: 'finished clips',
                 failed: 'failed clips',
                 all: 'EVERYTHING here, including clips still rendering' }[scope];
  closeMenus();
  if (!await ask({ title: `Remove ${what}?`, danger: true, yes: 'Remove',
                   why: `${n != null ? `${n} clip(s) ` : ''}in “${wsName}”. `
                      + 'The files are deleted from the server and cannot be recovered.' })) return;
  try {
    const r = await api('api/jobs?' + q({ scope }), 'DELETE');
    page = 0; picked.clear(); paintSel(); refreshClips();
    toast(r.deleted ? `${r.deleted} removed` : 'Nothing matched',
          { kind: r.deleted ? 'ok' : '' });
  } catch (e) { oops(e); }
}));

/* ---- download all ---- */
const nudge = () => [1200, 3000, 6000, 12000].forEach(ms => setTimeout(() => refreshClips(), ms));
/** Whether the download should go ahead. Asks first when it would be short. */
async function zipConfirmed(all, fresh) {
  const busy = stats.busy || 0;
  // The trap: "Download all" means all *finished* clips, so starting it mid-run
  // hands over a short archive that looks like a broken one. That cost a bug
  // report — the zip was correct and complete, it simply predated most of the
  // batch, and nothing on the way out said so.
  if (busy) {
    return ask({
      title: `${busy} of ${all + busy} still rendering`,
      yes: `Take the ${all} ready now`,
      no: 'Wait for the rest',
      why: 'A zip only ever holds clips that have finished, so this one would '
         + `have ${all} in it, not ${all + busy}. The rest keep rendering either `
         + 'way — come back when Working reads zero and take the lot in one go.',
    });
  }
  // Once the whole batch is collected the greyed-out rows have promised you
  // already have it, so re-fetching has to be something you meant.
  if (!fresh) {
    return ask({ title: 'Download the whole batch again?',
                 why: `You have already collected ${all === 1 ? 'this clip' : `all ${all} clips`}.`,
                 yes: 'Download again' });
  }
  return true;
}

$('zip').addEventListener('click', async (e) => {
  const z = $('zip'), all = +z.dataset.all || 0, fresh = +z.dataset.fresh || 0;
  // Say what this click thinks it is doing. "It only downloaded four" was
  // impossible to place from the server, because a click that never becomes a
  // request leaves no trace at all — not in nginx, not here, nowhere.
  report('zip-click', new Error(
    `all=${all} fresh=${fresh} busy=${stats.busy || 0} off=${z.classList.contains('off')} href=${z.href}`));
  if (!all) {
    e.preventDefault();
    if (stats.busy) toast('Nothing has finished yet', { body:
      `${stats.busy} still rendering — a zip only holds clips that are done.` });
    return;
  }
  // Only take the navigation over when there is actually something to ask.
  // Cancelling the anchor and re-navigating from script after an `await` costs
  // the click its user-gesture context, and a browser may then refuse the
  // download outright — silently, which is the worst way to lose one.
  if (!(stats.busy || 0) && fresh) {
    toast('Building your zip', { body: 'Large batches take a few seconds to pack.', kind: 'work' });
    nudge();
    return;                              // let the browser follow the href itself
  }
  e.preventDefault();
  if (!await zipConfirmed(all, fresh)) return;
  location.href = z.href;
  toast('Building your zip', { body: 'Large batches take a few seconds to pack.', kind: 'work' });
  nudge();
});
$('zipNew').addEventListener('click', async (e) => {
  // Same guard, and the same care about the user gesture: only intercept when
  // there is a question to ask.
  const zn = $('zipNew'), fresh = +$('zip').dataset.fresh || 0;
  if (!(stats.busy || 0)) { toast('Building your zip', { kind: 'work' }); nudge(); return; }
  e.preventDefault();
  if (!await zipConfirmed(fresh, true)) return;
  location.href = zn.href;
  toast('Building your zip', { kind: 'work' }); nudge();
});

/* ═════════════════════════════════ preview ══════════════════════════════ */

let mo = null;
function openPreview(j) {
  mo = j;
  const got = !!j.downloaded_at;
  $('mv').src = `api/jobs/${j.id}/preview`;
  $('mn').textContent = j.filename;
  $('mChip').innerHTML = `${ic('check_circle', 13)}${got ? 'Downloaded' : 'Ready'}`;
  $('mMeta').textContent = jobBits(j, true);
  $('mNote').hidden = !j.has_words;
  // Same rule as the tile's button: once a clip is collected this stops being a
  // way to collect it. Otherwise the preview is a back door around the very
  // thing that dimming the tile promised.
  $('mEdit').hidden = !j.has_words;
  const d = $('md');
  d.classList.toggle('off', got);
  d.innerHTML = got ? `${ic('check')}Got it` : `${ic('download')}Download`;
  if (got) {
    d.removeAttribute('href'); d.removeAttribute('download'); d.setAttribute('aria-disabled', 'true');
    d.onclick = null;
  } else {
    d.href = `api/jobs/${j.id}/download`; d.setAttribute('download', ''); d.removeAttribute('aria-disabled');
    d.onclick = () => setTimeout(refreshClips, 900);
  }
  openModal('modal');
}
function closePreview() {
  closeModal('modal');
  const v = $('mv'); v.pause(); v.removeAttribute('src'); v.load(); mo = null;
}
$('mx').addEventListener('click', closePreview);
$('mEdit').addEventListener('click', () => {
  const j = mo;                    // closePreview clears it
  closePreview();
  if (j) openCapEditor(j);
});

/* ═════════════════════════════ caption editor ═══════════════════════════ */
/*
   Whisper mishears. Until this existed the only fix was to upload the clip
   again and hope for a different answer, which the same audio rarely gives you.

   The transcript is the interface, and the DOM is the model. Each chip carries
   its own start/end in dataset, so `readWords()` can rebuild the whole word list
   from what is on screen at any moment — which is why nothing here has to track
   indices, and why a chip going away mid-click cannot desync anything.

   Two behaviours fall out of that for free: typing a space inside a word splits
   it in two across its own span, and emptying a word deletes it.
*/

let capJob = null, capWords = [], capWas = '[]', capLang = '', capAt = -1;

function splitSpan(w, parts) {
  // Character-proportional, the same approximation ass-generator.js uses when
  // Whisper hands back segments instead of words. It keeps the karaoke roughly
  // in step without pretending to know where the new word really starts.
  const total = parts.reduce((n, p) => n + p.length, 0) || 1;
  const span = Math.max(0.06, w.end - w.start);
  let cur = w.start;
  return parts.map((p) => {
    const d = (p.length / total) * span;
    const one = { text: p, start: cur, end: cur + d };
    cur += d;
    return one;
  });
}

/** The word list as the boxes currently read — the only place it comes from. */
function readWords() {
  return Array.from($('capWords').children).flatMap((span) => {
    const raw = span.querySelector('b').textContent.replace(/\s+/g, ' ').trim();
    if (!raw) return [];                                    // emptied → dropped
    const w = { start: Number(span.dataset.s), end: Number(span.dataset.e) };
    const parts = raw.split(' ');
    return parts.length === 1 ? [{ text: raw, ...w }] : splitSpan(w, parts);
  });
}

function paintCapMeta() {
  const n = capWords.length;
  $('capMeta').textContent = `${n} word${n === 1 ? '' : 's'}`
    + (capLang ? ` · ${capLang}` : '')
    + (JSON.stringify(capWords) === capWas ? '' : ' · edited');
}

function drawCapWords() {
  $('capWords').replaceChildren(...capWords.map((w) => {
    const span = document.createElement('span');
    span.className = 'w';
    span.dataset.s = w.start; span.dataset.e = w.end;
    const b = document.createElement('b');
    // plaintext-only is the one that cannot take markup or line breaks; where it
    // is not understood the paste handler below covers the same ground.
    try { b.contentEditable = 'plaintext-only'; } catch { b.contentEditable = 'true'; }
    b.spellcheck = false;
    b.textContent = w.text;
    const x = document.createElement('button');
    x.type = 'button'; x.className = 'x'; x.tabIndex = -1;
    x.title = 'Remove this word'; x.setAttribute('aria-label', `Remove “${w.text}”`);
    x.innerHTML = ic('x', 12);
    span.append(b, x);
    return span;
  }));
  capAt = -1;
  paintCapMeta();
}

/** Pull the boxes back into the model, redrawing only if the list changed shape. */
function syncCapWords() {
  const before = capWords.length;
  capWords = readWords();
  // A split or a deletion changes the list. A plain correction does not, and
  // redrawing then would only take the cursor away mid-sentence.
  if (capWords.length !== before) drawCapWords();
  else paintCapMeta();
}

async function openCapEditor(j) {
  let d;
  try { d = await api(`api/jobs/${j.id}/transcript`); }
  catch (e) { return oops(e); }
  if (!d.editable) {
    return toast('These captions cannot be edited', { body: d.blocked_because, kind: 'bad' });
  }
  capJob = j;
  capWords = d.words.map((w) => ({ ...w }));
  capWas = JSON.stringify(capWords);
  capLang = d.language || '';
  $('capErr').textContent = '';
  $('cv').src = `api/jobs/${j.id}/preview`;
  drawCapWords();
  openModal('capModal');
}

async function closeCapEditor(force) {
  if (!force && JSON.stringify(readWords()) !== capWas) {
    if (!await ask({ title: 'Discard your edits?', danger: true, yes: 'Discard',
                     no: 'Keep editing',
                     why: 'The clip keeps the captions it already has.' })) return;
  }
  closeModal('capModal');
  const v = $('cv'); v.pause(); v.removeAttribute('src'); v.load();
  capJob = null; capWords = []; capAt = -1;
}

$('capWords').addEventListener('focusout', (e) => {
  if (e.target.tagName === 'B') syncCapWords();
});
$('capWords').addEventListener('mousedown', (e) => {
  // Pressing ✕ must not blur the chip first: that would redraw the list and
  // leave this click landing on a button no longer in the document.
  if (e.target.closest('.x')) e.preventDefault();
});
$('capWords').addEventListener('click', (e) => {
  const x = e.target.closest('.x');
  if (x) {
    x.closest('.w').remove();
    capWords = readWords();
    drawCapWords();
    return;
  }
  const b = e.target.closest('b');
  if (!b) return;
  // Jump the video to the word you are about to fix — you nearly always need to
  // hear it again before you know what it should say.
  const at = Number(b.closest('.w').dataset.s);
  if (Number.isFinite(at)) { try { $('cv').currentTime = Math.max(0, at - 0.15); } catch {} }
});
$('capWords').addEventListener('keydown', (e) => {
  if (e.target.tagName !== 'B') return;
  // Enter commits rather than opening a second line, and Escape gets out of the
  // word without closing the whole editor from under you.
  if (e.key === 'Enter') { e.preventDefault(); e.target.blur(); }
  else if (e.key === 'Escape') { e.stopPropagation(); e.target.blur(); }
});
$('capWords').addEventListener('paste', (e) => {
  if (e.target.tagName !== 'B') return;
  e.preventDefault();
  const t = (e.clipboardData || window.clipboardData).getData('text').replace(/\s+/g, ' ');
  document.execCommand('insertText', false, t);
});

$('cv').addEventListener('timeupdate', () => {
  const t = $('cv').currentTime;
  const at = capWords.findIndex((w) => t >= w.start && t < w.end);
  if (at === capAt) return;
  const kids = $('capWords').children;
  kids[capAt]?.classList.remove('on');
  kids[at]?.classList.add('on');
  if (kids[at] && !$('cv').paused) kids[at].scrollIntoView({ block: 'nearest' });
  capAt = at;
});

$('capReset').addEventListener('click', () => { capWords = JSON.parse(capWas); drawCapWords(); });
$('capCancel').addEventListener('click', () => closeCapEditor());
$('capSave').addEventListener('click', async () => {
  if (!capJob) return;
  capWords = readWords();                 // whatever is in the boxes right now
  $('capErr').textContent = '';
  if (!capWords.length) {
    $('capErr').textContent = 'There are no words left to burn in.';
    return;
  }
  const btn = $('capSave'), n = capWords.length;
  btn.disabled = true; btn.innerHTML = `${ic('loader', 16, 'spin')}Sending…`;
  try {
    await api(`api/jobs/${capJob.id}/recaption`, 'POST', { words: capWords });
    capWas = JSON.stringify(capWords);     // saved, so closing has nothing to discard
    await closeCapEditor(true);
    toast('Re-rendering with your edits', { kind: 'work',
      body: `${n} words · no new transcription, only the captions are rendered again` });
    refreshClips(); nudge();
  } catch (e) {
    $('capErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { btn.disabled = false; btn.innerHTML = `${ic('retry')}Re-render`; }
});

/* ════════════════════════════════ password ══════════════════════════════ */

let forced = false;
const PW_MIN = 10;
function openPasswordModal(force) {
  forced = !!force;
  $('pwTitle').textContent = force ? 'Choose a new password' : 'Change password';
  $('pwWhy').textContent = force
    ? 'Your admin set a temporary one. Pick your own to continue.' : '';
  $('pwWhy').hidden = !force;
  $('pwChip').hidden = !force;
  $('curWrap').hidden = force;
  $('pwCancel').hidden = force;
  $('pwSave').textContent = force ? 'Save and continue' : 'Save';
  $('pwErr').textContent = ''; $('np').value = ''; $('np2').value = ''; $('cur').value = '';
  paintPwMeter();
  openModal('pwModal');
  setTimeout(() => (force ? $('np') : $('cur')).focus(), 40);
}
/** At least ten characters, said in words and shown as a bar that turns green. */
function paintPwMeter() {
  const n = $('np').value.length, ok = n >= PW_MIN;
  $('pwMeter').classList.toggle('ok', ok);
  $('pwMeter').firstElementChild.style.width = Math.min(100, n / PW_MIN * 100) + '%';
  $('pwRule').classList.toggle('ok', ok);
  $('pwRule').innerHTML = `${ic(ok ? 'check_circle' : 'info', 14)}<span>${ok
    ? 'Long enough' : `At least ${PW_MIN} characters${n ? ` · ${PW_MIN - n} to go` : ''}`}</span>`;
}
on('np', 'input', paintPwMeter);
async function savePassword() {
  const cur = $('cur').value, np = $('np').value, np2 = $('np2').value;
  $('pwErr').textContent = '';
  if (!forced && !cur) { $('pwErr').textContent = 'Type your current password first.'; $('cur').focus(); return; }
  if (np.length < PW_MIN) { $('pwErr').textContent = `The new password needs at least ${PW_MIN} characters.`; $('np').focus(); return; }
  if (np !== np2) { $('pwErr').textContent = 'The two new passwords are not the same.'; $('np2').focus(); return; }
  const b = $('pwSave'); b.disabled = true;
  try {
    await api('api/me/password', 'POST', { current: cur, new: np });
    closeModal('pwModal');
    forced = false;
    toast('Password changed', { kind: 'ok' });
  } catch (e) { $('pwErr').textContent = e.message; }
  finally { b.disabled = false; }
}
on('pwSave', 'click', savePassword);
on('pwForm', 'submit', (e) => { e.preventDefault(); savePassword(); });
on('pwCancel', 'click', () => closeModal('pwModal'));
$('pwBtn').addEventListener('click', () => { closeMenus(); openPasswordModal(false); });

/* ═════════════════════════════ command palette ══════════════════════════ */

let cmds = [], cmdAt = 0;

function commands() {
  const out = [];
  if (ws) {
    out.push({ g: 'Reels', t: 'Library', ic: 'grid', run: () => setTab('rlib') });
    out.push({ g: 'Reels', t: 'Create reels', ic: 'sparkles', run: () => setTab('create') });
    out.push({ g: 'Reels', t: 'Clips', ic: 'film', run: () => setTab('reels') });
    out.push({ g: 'Images', t: 'Pictures', ic: 'image', run: () => setTab('ipics') });
    out.push({ g: 'Images', t: 'Create & edit', ic: 'sliders', run: () => setTab('images') });
    out.push({ g: 'Images', t: 'Results', ic: 'layers', run: () => setTab('iresults') });
  }
  out.push({ g: 'Go', t: 'All workspaces', ic: 'home', sub: 'G W', run: showWorkspaces });
  for (const w of spaces) {
    if (w.id === ws) continue;
    out.push({ g: 'Workspaces', t: w.name, ws: w.name, sub: `${w.clips} clip${w.clips === 1 ? '' : 's'}`,
               run: () => openWorkspace(w.id) });
  }
  out.push({ g: 'Do', t: 'New workspace', ic: 'plus', sub: 'N', run: newWorkspace });
  if (ws) {
    out.push({ g: 'Do', t: 'Upload clips', ic: 'upload', sub: 'U',
               run: () => { setTab('reels'); $('picker').click(); } });
    out.push({ g: 'Do', t: 'Download all', ic: 'download', sub: 'D',
               run: () => { setTab('reels'); $('zip').click(); } });
    out.push({ g: 'Do', t: 'Rename this workspace', ic: 'pencil', run: renameCurrent });
  }
  out.push({ g: 'Account', t: 'Settings', ic: 'settings', run: () => location.href = 'settings' });
  out.push({ g: 'Account', t: 'Google Cloud', ic: 'cloud', run: () => location.href = 'settings#google' });
  if (me?.is_admin) out.push({ g: 'Account', t: 'People', ic: 'users', run: () => location.href = 'admin' });
  out.push({ g: 'Account', t: 'Change password', ic: 'key', run: () => openPasswordModal(false) });
  out.push({ g: 'Account', t: 'Keyboard shortcuts', ic: 'command', sub: '?', run: () => openModal('keysModal') });
  out.push({ g: 'Account', t: 'Sign out', ic: 'logout', run: signOut });
  return out;
}

function drawCmds() {
  const term = $('cmdQ').value.trim().toLowerCase();
  cmds = commands().filter(c => !term || (c.t + ' ' + c.g).toLowerCase().includes(term));
  cmdAt = Math.min(cmdAt, Math.max(0, cmds.length - 1));
  let html = '', group = null;
  cmds.forEach((c, i) => {
    if (c.g !== group) { group = c.g; html += `<div class="cp-h" role="presentation">${esc(c.g)}</div>`; }
    const mark = c.ws ? `<span class="ws-sw" style="width:28px;height:28px;font-size:12.5px">${esc(initial(c.ws))}</span>`
                      : `<span class="cp-ic">${ic(c.ic, 16)}</span>`;
    html += `<div class="cp-i${i === cmdAt ? ' on' : ''}" id="cmd-${i}" role="option" aria-selected="${i === cmdAt}"
        data-i="${i}">${mark}<span class="cp-t">${esc(c.t)}</span>${
        c.sub ? `<small class="num">${esc(c.sub)}</small>` : ''}</div>`;
  });
  $('cmdList').innerHTML = html
    || `<div class="empty flat" style="padding:28px">${ic('search', 18)}<b>Nothing matches</b>Try another word.</div>`;
  $('cmdQ').setAttribute('aria-activedescendant', cmds.length ? `cmd-${cmdAt}` : '');
  $('cmdList').querySelector('.cp-i.on')?.scrollIntoView({ block: 'nearest' });
}
function openPalette() {
  cmdAt = 0; $('cmdQ').value = '';
  openModal('palette'); drawCmds();
  // Focus inside the tap itself, or a phone will not raise its keyboard.
  $('cmdQ').focus({ preventScroll: true });
}
function runCmd(i) {
  const c = cmds[i]; if (!c) return;
  closeModal('palette');
  setTimeout(c.run, 10);
}
$('cmdQ').addEventListener('input', () => { cmdAt = 0; drawCmds(); });
$('cmdQ').addEventListener('keydown', (e) => {
  if (e.key === 'ArrowDown') { e.preventDefault(); cmdAt = Math.min(cmdAt + 1, cmds.length - 1); drawCmds(); }
  else if (e.key === 'ArrowUp') { e.preventDefault(); cmdAt = Math.max(cmdAt - 1, 0); drawCmds(); }
  else if (e.key === 'Enter') { e.preventDefault(); runCmd(cmdAt); }
});
$('cmdList').addEventListener('click', (e) => {
  const c = e.target.closest('[data-i]'); if (c) runCmd(Number(c.dataset.i));
});
$('cmdHint').addEventListener('click', openPalette);
$('keysBtn').addEventListener('click', () => { closeMenus(); openModal('keysModal'); });
$('keysClose').addEventListener('click', () => closeModal('keysModal'));

/* ═══════════════════════════════ keyboard ═══════════════════════════════ */

const typing = () => {
  const a = document.activeElement;
  return a && (a.tagName === 'INPUT' || a.tagName === 'TEXTAREA' || a.tagName === 'SELECT'
               || a.isContentEditable);
};
let chord = null, chordAt = 0;

document.addEventListener('keydown', (e) => {
  // Command palette works even while typing, because that is the point of it.
  // Not every keydown carries a `key`. Autofill, IME composition and anything
  // dispatched synthetically can arrive without one, and reading `.toLowerCase()`
  // off undefined killed this whole handler — taking every shortcut in the app
  // with it, silently, for the rest of the page's life.
  if (typeof e.key !== 'string') return;
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    if (forced) return;
    topModal() === 'palette' ? closeModal('palette') : openPalette();
    return;
  }
  if (e.key === 'Escape') {
    const m = $$('.menu.open')[0];
    if (m) { e.preventDefault(); closeMenus(); menuToggleOf(m)?.focus(); return; }
    if (closeTop()) { e.preventDefault(); return; }
    if (typing()) { document.activeElement.blur(); return; }
    // Only *then* does Escape mean "go up a level". It used to mean that from
    // anywhere, including mid-sentence in the prompt box, which threw the
    // composer away without asking.
    if (ws) { e.preventDefault(); showWorkspaces(); }
    return;
  }
  if (typing() || modalStack.length || e.metaKey || e.ctrlKey || e.altKey) return;

  const k = e.key.toLowerCase();

  // g-then-letter, the vim-ish jump. Expires after a second so a stray g does
  // not lie in wait.
  if (chord === 'g' && Date.now() - chordAt < 1000) {
    chord = null;
    const go = { w: showWorkspaces, c: () => ws && setTab('create'),
                 i: () => ws && setTab('images'), p: () => ws && setTab('ipics'),
                 l: () => ws && setTab('rlib'), r: () => ws && setTab('reels') }[k];
    if (go) { e.preventDefault(); go(); }
    return;
  }
  if (k === 'g') { chord = 'g'; chordAt = Date.now(); return; }
  chord = null;

  if (k === '?') { e.preventDefault(); openModal('keysModal'); }
  else if (k === 'n') { e.preventDefault(); newWorkspace(); }
  else if (k === '/' && ws) { e.preventDefault(); setTab('reels'); setTimeout(() => $('q').focus(), 30); }
  else if (k === 'u' && ws) { e.preventDefault(); setTab('reels'); setTimeout(() => $('picker').click(), 30); }
  else if (k === 'd' && ws) { e.preventDefault(); setTab('reels'); setTimeout(() => $('zip').click(), 30); }
});

/* ═══════════════════════════════ menus ══════════════════════════════════ */

/* A .menu holds a toggle (aria-haspopup) and a .pop. One is open at a time; a
   click anywhere else, Escape, or picking an item closes it. */
const menuToggleOf = (m) => m.querySelector('[aria-haspopup]');
function openMenu(id) {
  closeMenus();
  const m = $(id); if (!m) return;
  m.classList.add('open');
  menuToggleOf(m)?.setAttribute('aria-expanded', 'true');
}
function closeMenus() {
  for (const m of $$('.menu.open')) {
    m.classList.remove('open');
    menuToggleOf(m)?.setAttribute('aria-expanded', 'false');
  }
}
const menuItems = (m) => $$('.pop-i, .mcard', m).filter(x => !x.disabled && x.offsetParent);
/** Wire a menu's toggle. From the keyboard (a click with no pointer behind
    it) the first item, or the current one, takes the focus. */
function menuToggle(btnId, menuId) {
  on(btnId, 'click', (e) => {
    e.stopPropagation();
    const was = $(menuId).classList.contains('open');
    closeMenus();
    if (was) return;
    openMenu(menuId);
    if (e.detail === 0) {
      const items = menuItems($(menuId));
      (items.find(x => x.getAttribute('aria-checked') === 'true') || items[0])?.focus();
    }
  });
}
menuToggle('userBtn', 'userMenu');
menuToggle('rmBtn', 'rmMenu');
document.addEventListener('click', (e) => {
  if (!e.target.closest('.menu.open')) closeMenus();
});
// Up and down walk an open menu; Escape (in the keyboard handler) closes it.
document.addEventListener('keydown', (e) => {
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
  const m = document.activeElement?.closest?.('.menu.open'); if (!m) return;
  const items = menuItems(m); if (!items.length) return;
  e.preventDefault();
  const i = items.indexOf(document.activeElement);
  items[i < 0 ? 0 : Math.max(0, Math.min(items.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)))].focus();
});

async function signOut() {
  await fetch('api/logout', { method: 'POST' });
  location.href = 'login';
}
$('outBtn').addEventListener('click', signOut);
$('home').addEventListener('click', (e) => { e.preventDefault(); showWorkspaces(); });

/* ═══════════════════════════════ polling ════════════════════════════════ */

function schedule() {
  clearTimeout(timer);
  if (document.hidden) return;          // resumed by the visibility handler
  let busy = false, fn = refreshWorkspaces;
  if (ws && tab === 'reels')       { busy = !!(stats.busy || uploading); fn = refreshClips; }
  else if (ws && (tab === 'iresults' || tab === 'images')) { busy = imgBusy; fn = refreshImages; }
  else if (ws && tab === 'create') {
    busy = genBusy || batchBusy || lrBusy;
    // A long batch is the one thing here that runs for an hour, so its progress
    // and its effect on the libraries have to keep arriving without a reload.
    fn = () => Promise.all([refreshGenerations(), refreshBatches(), refreshLongReels()])
                 .then(() => { if (genMode === 'batch') refreshPlan(); });
  }
  else if (ws && (tab === 'rlib' || tab === 'ipics')) { return; }  // on-demand only
  else if (ws)                     { return; }
  else                             { busy = spaces.some(w => w.busy); }
  timer = setTimeout(() => { Promise.resolve(fn()).finally(schedule); }, busy ? 2500 : 12000);
}

async function refreshWorkspaces() {
  try {
    await loadWorkspaces();
    paintRail();
    if (!ws) { drawWorkspaces(); paintTitle(); loadWsPosters(); }
  } catch { /* transient */ }
}

// A tab left open overnight used to poll all night for nobody.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { clearTimeout(timer); return; }
  // Coming back to a tab that has been hidden for an hour: pull everything
  // fresh rather than waiting for the next tick.
  if (ws && tab === 'reels') refreshClips();
  else if (ws && (tab === 'iresults' || tab === 'images')) refreshImages();
  else if (ws && tab === 'create') {
    refreshGenerations(); refreshBatches(); refreshLongReels(); refreshPlan();
  }
  else if (!ws) refreshWorkspaces();
  schedule();
});

/* ════════════════════════════════ start ════════════════════════════════ */

/** Settings and People link back in with a hash: ./#clips opens the last
    workspace at Clips, ./#search the palette. Read once and dropped, so a
    reload does not repeat it. */
const DEEP = { create: 'create', library: 'rlib', clips: 'reels', pictures: 'ipics',
               images: 'images', results: 'iresults' };
function deepLink() {
  const h = location.hash.slice(1);
  if (!h) return;
  history.replaceState(null, '', location.pathname + location.search);
  if (me.must_change) return;
  if (DEEP[h]) { if (spaces.length) goTab(DEEP[h]); }
  else if (h === 'search') openPalette();
  else if (h === 'password') openPasswordModal(false);
  else if (h === 'shortcuts') openModal('keysModal');
}

(async function start() {
  try {
    me = await api('api/me');
    const who = me.name || me.email;
    $('userName').textContent = who;
    $('userAv').textContent = initial(who);
    $('userRole').textContent = me.is_admin ? 'Admin' : 'Member';
    $('userEmail').textContent = me.email;
    $('adminLink').hidden = !me.is_admin;
    $('shAdmin').hidden = !me.is_admin;
    if (me.must_change) openPasswordModal(true);
    await loadWorkspaces();
    showWorkspaces();
    deepLink();
    window.addEventListener('hashchange', deepLink);
  } catch (e) {
    if (!String(e.message).includes('signed out')) setTimeout(start, 4000);
  }
})();

/* ══════════════════════════════ image generation ═════════════════════════ */
/*
   Nano Banana, mostly for editing. The result is not a file you download — it
   is a Library asset, sitting beside the originals, ready to pair with a
   voice-over like any uploaded picture. That is the whole reason it lives in
   this app rather than a browser tab somewhere else.

   Editing many at once is the default mode, because one instruction across
   forty photos is the realistic job; "from a description" is the exception.
*/

let imgModels = [], imgModel = null, imgMode = 'edit', imgBusy = false, imgPage = 0;
let imgRows = [];
const IMG_PER = 12;

async function loadImageModels() {
  if (!imgModels.length) {
    try { imgModels = (await api('api/models')).models.filter(m => m.kind === 'image'); }
    catch { return; }
    imgModel = imgModels[0] || null;
  }
  drawImageModels();
}

function drawImageModels() {
  $('imgNeedsGoogle').hidden = !!(google && google.linked);
  if (!imgModels.length) {
    $('imgModelCards').innerHTML =
      '<div class="empty flat"><b>No image models available</b>'
      + 'Nothing in <code>app/models.json</code> is marked <code>kind: image</code>.</div>';
    paintImgSum();
    return;
  }
  // The list price per picture, as the catalogue gives it — never a total.
  $('imgModelCards').innerHTML = imgModels.map(m => {
    const on = imgModel && m.id === imgModel.id;
    return `<button class="mcard${on ? ' on' : ''}" type="button" role="radio" aria-checked="${on}"
        data-im="${escAttr(m.id)}"><span style="min-width:0"><b>${esc(m.label)}</b>
        <small>${esc(m.blurb || '')}</small></span>
      <span class="mono num">${usd(m.usd_per_image)}<small>/image</small></span></button>`;
  }).join('');
  const fill = (el, vals, keep) => {
    el.innerHTML = vals.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    if (keep && vals.includes(keep)) el.value = keep;
  };
  fill($('imgAsp'), imgModel.aspect_ratios, $('imgAsp').value || '9:16');
  fill($('imgSize'), imgModel.resolutions, $('imgSize').value || '1K');
  fill($('imgThink'), ['MINIMAL', 'LOW', 'MEDIUM', 'HIGH'], $('imgThink').value || 'MINIMAL');
  paintImgSum();
}

$('imgModelCards').addEventListener('click', (e) => {
  const c = e.target.closest('[data-im]'); if (!c) return;
  imgModel = imgModels.find(m => m.id === c.dataset.im);
  drawImageModels();
  $('imgModelCards').querySelector('.mcard.on')?.focus();
});
$('imgModelCards').addEventListener('keydown', (e) => {
  // A radio group: the arrows move the choice.
  if (!['ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight'].includes(e.key)) return;
  e.preventDefault();
  const all = $$('.mcard', $('imgModelCards')), i = all.indexOf(document.activeElement);
  const next = all[Math.max(0, Math.min(all.length - 1, i + (e.key === 'ArrowDown' || e.key === 'ArrowRight' ? 1 : -1)))];
  next?.click();
});

function setImgMode(m) {
  imgMode = m;
  segOn($('imgModes'), 'i', imgMode);
  paintImgSource();
}
$('imgModes').addEventListener('click', (e) => {
  const b = e.target.closest('[data-i]'); if (b) setImgMode(b.dataset.i);
});

/** The pictures an edit will run on, as thumbnails: the first five, a count
    of the rest, and a way back to Pictures to choose. */
function paintImgSource() {
  const ids = [...LIB.images.picked], n = ids.length;
  const editing = imgMode === 'edit';
  $('imgSourceNote').hidden = !editing;
  $('cImgSel').textContent = editing && n ? n : '';
  $('imgPromptLabel').textContent = editing ? 'What should change?' : 'Describe the picture';
  $('imgPrompt').placeholder = editing
    ? 'Make the lighting warm golden hour. Keep everything else identical.'
    : 'A woman in her 40s in a sunlit kitchen, shot on a phone, natural light…';
  $('imgSourceText').textContent = n
    ? `· ${n} selected. Each gets the same instruction, and every result is a new picture beside the original.`
    : '· none selected yet. Choose them in Pictures, or switch to Create.';
  const shown = ids.slice(0, 5);
  setHtml($('imgThumbs'), shown.map(id =>
      `<span class="ithumb"><img src="api/library/photos/${encodeURIComponent(id)}/file" alt="" loading="lazy"></span>`).join('')
    + (n > shown.length ? `<span class="ithumb more num">+${n - shown.length}</span>` : '')
    + `<button class="ithumb add" type="button" data-pick="1" aria-label="Choose from Pictures"
        title="Choose from Pictures">${ic('plus', 18)}</button>`);
  paintImgSum();
}
on('imgThumbs', 'click', (e) => { if (e.target.closest('[data-pick]')) setTab('ipics'); });

/** What the button will make. No money: each model shows its list price. */
function paintImgSum() {
  const n = imgMode === 'edit' ? LIB.images.picked.size : 1;
  $('imgSum').textContent = imgMode === 'edit' && !n ? 'Nothing selected' : `${n} picture${n === 1 ? '' : 's'}`;
  $('imgSumModel').textContent = imgModel ? `with ${imgModel.label}` : '';
  const linked = !!(google && google.linked);
  const ready = linked && !!imgModel && (imgMode === 'text' || n > 0);
  $('imgGo').disabled = !ready;
  $('imgGo').title = !linked ? 'Link a Google Cloud account first'
                   : !imgModel ? 'No image model available'
                   : !ready ? 'Choose the pictures to edit first' : '';
  $('imgGo').innerHTML = `${ic('sparkles')}${imgMode === 'edit' && n > 1 ? `Edit ${n} pictures` : 'Generate'}`
    + `<kbd>${MAC ? '⌘' : 'Ctrl'} ↵</kbd>`;
}

on('imgPrompt', 'keydown', (e) => {
  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); $('imgGo').click(); }
});

on('imgGo', 'click', async () => {
  if ($('imgGo').disabled) return;
  const prompt = $('imgPrompt').value.trim();
  $('imgErr').textContent = '';
  if (!prompt) { $('imgErr').textContent = 'Say what to make, or what to change.'; $('imgPrompt').focus(); return; }
  const n = imgMode === 'edit' ? LIB.images.picked.size : 1;
  if (!await ask({ title: `Generate ${n} picture${n === 1 ? '' : 's'}?`,
                   yes: 'Start',
                   why: `Each one is a ${imgModel.label} call billed to your own Google project. `
                      + 'Results appear in Results and in Pictures.' })) return;
  const b = $('imgGo');
  b.disabled = true; b.innerHTML = `${ic('loader', 16, 'spin')}Queueing…`;
  try {
    const body = { workspace_id: ws, model_id: imgModel.id, prompt,
                   aspect_ratio: $('imgAsp').value, image_size: $('imgSize').value,
                   thinking_level: $('imgThink').value };
    if (imgMode === 'edit') body.source_ids = [...LIB.images.picked];
    const r = await api('api/images', 'POST', body);
    toast(`${r.queued} queued`, { kind: 'work',
      body: 'They appear under Results, and in your pictures, as they finish.' });
    LIB.images.picked.clear();
    imgPage = 0;
    refreshImages(); paintImgSource();
  } catch (e) {
    $('imgErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { paintImgSum(); }
});

/** "3 of 13" while a multi-picture edit runs.
    A long edit and nothing happening look identical without this — which is the
    single most common reason to think something is broken when it is not. */
function paintImgProgress(b) {
  const panel = $('imgProgress');
  if (!b || b.total < 2) { panel.hidden = true; return; }
  panel.hidden = false;
  const settled = b.done + b.failed;
  const running = b.working > 0;
  $('imgProgTitle').textContent = running
    ? `Working on picture ${Math.min(settled + 1, b.total)} of ${b.total}`
    : `Finished ${b.done} of ${b.total}`;
  $('imgProgMeta').textContent = [
    `${b.done} done`,
    b.failed ? `${b.failed} failed` : '',
    running ? `${b.working} in flight` : '',
  ].filter(Boolean).join(' · ');
  const pct = (n) => (b.total ? (n / b.total * 100).toFixed(2) : 0) + '%';
  $('imgBarOk').style.width = pct(b.done);
  $('imgBarNo').style.width = pct(b.failed);
  $('imgBarGo').style.width = pct(b.working);
}

function imgRow(g) {
  const busy = g.status === 'queued' || g.status === 'working';
  const failed = g.status === 'failed';
  const kind = g.status === 'done' ? 'ready' : failed ? 'failed' : g.status === 'queued' ? 'queued' : 'working';
  const label = g.status === 'done' ? 'Ready' : failed ? 'Failed' : g.status === 'queued' ? 'Queued' : 'Working';
  const before = g.source_asset_id
    ? `<span class="ba-i"><img src="api/library/photos/${encodeURIComponent(g.source_asset_id)}/file" alt="" loading="lazy"><em>Before</em></span>` : '';
  const after = g.asset_id
    ? `<span class="ba-i"><img src="api/library/photos/${encodeURIComponent(g.asset_id)}/file" alt="" loading="lazy">${before ? '<em>After</em>' : ''}</span>`
    : `<span class="ba-i${failed ? ' fail' : ''}">${failed ? ic('x_circle', 20) : ic('image', 20)}${busy ? '<span class="shim"></span>' : ''}</span>`;
  const meta = [g.source_asset_id ? 'Edit' : 'From a description', g.aspect_ratio, g.image_size, ago(g.created_at)]
    .filter(Boolean).join(' · ');
  const a = [chip(kind, label)];
  if (g.asset_id) {
    a.push(`<button class="btn btn-gh btn-sm" type="button" data-icmp="${escAttr(g.id)}">${ic('eye', 14)}${
      g.source_asset_id ? 'Before and after' : 'View'}</button>`);
    a.push(`<a class="btn btn-sec btn-sm" href="api/library/photos/${encodeURIComponent(g.asset_id)}/file"
      download="picture-${escAttr(g.id)}.jpg">${ic('download', 14)}Download</a>`);
  }
  if (failed) a.push(`<button class="btn btn-sec btn-sm" type="button" data-iretry="${escAttr(g.id)}">${ic('retry', 14)}Retry</button>`);
  a.push(`<button class="ib sm bad" type="button" data-idel="${escAttr(g.id)}" aria-label="Remove from this list"
    title="Remove from this list">${ic('x', 15)}</button>`);
  return `<div class="rrow">
    <div class="ba">${before}${after}</div>
    <div class="rb"><b title="${escAttr(g.prompt_text || '')}">${esc(g.prompt_text || '')}</b>
      <p class="mut">${esc(meta)}</p>
      ${g.error ? `<div class="rerr">${esc(g.error)}${g.error_hint ? ` — ${esc(g.error_hint)}` : ''}</div>` : ''}</div>
    <div class="ra">${a.join('')}</div></div>`;
}

async function refreshImages() {
  // Both image tabs want this: Results for the list, Create & edit for the
  // progress bar underneath the composer.
  if (!ws || (tab !== 'iresults' && tab !== 'images')) return;
  let d;
  try { d = await api('api/images?' + q({ limit: IMG_PER, offset: imgPage * IMG_PER })); }
  catch { return; }
  const last = Math.max(0, Math.ceil((d.total || 0) / IMG_PER) - 1);
  if (imgPage > last) { imgPage = last; return refreshImages(); }
  imgBusy = (d.working || 0) > 0;
  imgRows = d.images || [];
  paintImgProgress(d.batch);
  $('nImg').textContent = d.total || '';
  drawShortPager($('imgPager2'), imgPage, d.total || 0, IMG_PER, 'ip');
  // The count is only shown when it is the whole story — on one page.
  const failed = imgRows.filter(g => g.status === 'failed').length;
  $('imgRetryAll').hidden = !failed;
  $('imgFailN').textContent = failed;
  $('imgFailN').hidden = (d.total || 0) > IMG_PER;
  if (!imgRows.length) {
    setHtml($('imgList'), `<div class="empty flat"><span class="empty-i">${ic('layers', 22)}</span>`
      + '<b>Nothing made here yet</b>Choose pictures and edit them, or describe one from scratch in Create &amp; edit.</div>');
    return;
  }
  setHtml($('imgList'), imgRows.map(imgRow).join(''));
}

on('imgPager2', 'click', (e) => {
  const b = e.target.closest('[data-ip]'); if (!b || b.disabled) return;
  imgPage = Math.max(0, Number(b.dataset.ip)); refreshImages();
});

$('imgList').addEventListener('click', async (e) => {
  const cmp = e.target.closest('[data-icmp]');
  if (cmp) {
    const g = imgRows.find(x => x.id === cmp.dataset.icmp);
    if (g) openCompare(g);
    return;
  }
  const r = e.target.closest('[data-iretry]'), d = e.target.closest('[data-idel]');
  try {
    if (r) { await api(`api/images/${r.dataset.iretry}/retry`, 'POST'); toast('Retrying', { kind: 'work' }); }
    else if (d) await api(`api/images/${d.dataset.idel}`, 'DELETE');
    else return;
    refreshImages();
  } catch (ex) { oops(ex); }
});

// Straight from either picture grid into the editor, with the ticks intact.
for (const id of ['picEditAI', 'imgEditAI']) on(id, 'click', () => {
  setImgMode('edit');
  setTab('images');
  setTimeout(() => $('imgPrompt').focus(), 40);
});

/* ─────────────────── before / after, and taking the file ─────────────────── */
/*
   An edit is only worth what it changed, and a thumbnail in a list is far too
   small to tell. Side by side at full size answers "did that actually do
   anything" in one glance, which is the question people actually have.
*/

function openCompare(g) {
  const after = `api/library/photos/${g.asset_id}/file`;
  const before = g.source_asset_id ? `api/library/photos/${g.source_asset_id}/file` : '';
  $('cmpB').src = after;
  $('cmpDlB').href = after;
  $('cmpDlB').setAttribute('download', `edited-${g.id}.jpg`);
  const fig = $('cmpA').closest('figure');
  if (before) {
    $('cmpA').src = before;
    $('cmpDlA').href = before;
    $('cmpDlA').setAttribute('download', `original-${g.id}.jpg`);
    fig.hidden = false; $('cmpDlA').hidden = false;
    $('cmpGrid').classList.remove('one');
    $('cmpTitle').textContent = 'Before and after';
    $('cmpWhy').textContent = 'The picture that went in, and what came back. '
      + 'The original is untouched — this is a new picture beside it.';
  } else {
    // Made from a description: there is no "before", and pretending otherwise
    // with an empty box would just look broken.
    fig.hidden = true; $('cmpDlA').hidden = true;
    $('cmpGrid').classList.add('one');
    $('cmpTitle').textContent = 'Result';
    $('cmpWhy').textContent = 'Made from a description, so there is nothing to compare it against.';
  }
  $('cmpMeta').textContent = [g.aspect_ratio, g.image_size].filter(Boolean).join(' · ');
  openModal('cmpModal');
}
on('cmpClose', 'click', () => closeModal('cmpModal'));

on('imgRetryAll', 'click', async () => {
  try {
    const r = await api('api/images/retry-failed', 'POST', { workspace_id: ws });
    toast(`Retrying ${r.retrying}`, { kind: 'work',
      body: 'Rate limits are backed off and retried automatically now, so these '
          + 'will take a little longer but should land.' });
    refreshImages();
  } catch (e) { oops(e); }
});
