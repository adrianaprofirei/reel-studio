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

const BUSY = ['uploading','preparing','queued','transcribing','queued_render','rendering'];
const LABEL = { uploading:'uploading', preparing:'preparing', queued:'queued',
  transcribing:'transcribing', queued_render:'waiting', rendering:'rendering',
  done:'ready', failed:'failed' };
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
let photos = [], texts = [], refPhoto = null, genBusy = false;
let query = '', sort = 'new', picked = new Set(), lastRow = null, jobsOnPage = [];
// Batch state. Declared up here with everything else rather than beside the
// batch code, because updateCost() and syncGo() are defined above it and would
// otherwise read genMode while it is still in the temporal dead zone.
let genMode = 'single', pairSrc = 'auto', plan = null, planTimer = null, batchBusy = false;
// Both lists in Create are paged: a workspace accumulates batches, and each one
// leaves a row per pair behind it, so the composer would otherwise sit on top of
// an ever-growing scroll.
const BATCH_PER = 5, GEN_PER = 8;
let batchPage = 0, genPage = 0;

const esc = (s) => { const d = document.createElement('div'); d.textContent = s ?? ''; return d.innerHTML; };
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

const { toast, ask, openModal, closeModal, topModal } = window.UI;
const modalStack = window.UI.stack;
const oops = (e) => toast(e.message || String(e), { body: e.hint || '', kind: 'bad' });

function closeTop() {
  const id = topModal();
  if (!id) return false;
  if (id === 'dlg') return false;        // ui.js owns Escape for the dialog
  if (id === 'modal') { closePreview(); return true; }
  // Async on purpose: it may stop to ask whether to throw the edits away, and
  // the editor stays open until that is answered.
  if (id === 'capModal') { closeCapEditor(); return true; }
  closeModal(id);
  return true;
}
// Click the backdrop to dismiss — but never the forced password change.
for (const id of ['modal','capModal','cmpModal','wsTplModal','pickModal','palette','keysModal']) {
  $(id).addEventListener('click', (e) => { if (e.target === $(id)) closeTop(); });
}

/* ═══════════════════════════════ the rail ════════════════════════════════ */

function paintRail() {
  const inside = !!ws;
  $('wsw').hidden = !inside;
  $('nav').hidden = !inside;
  $('nav2').hidden = !inside;
  $('navLbl').hidden = !inside;
  $('navLbl2').hidden = !inside;
  if (inside) {
    $('wswName').textContent = wsName;
    const w = spaces.find(x => x.id === ws);
    $('wswMeta').textContent = w ? `${w.clips} clip${w.clips === 1 ? '' : 's'}` : '';
    for (const el of [$('nav'), $('nav2')])
      for (const a of el.children) a.classList.toggle('sel', a.dataset.t === tab);
  }
  $('nReels').textContent = stats.total ? stats.total : '';
  $('nCreate').textContent = '';
  $('nLib').textContent = '';
}

function paintDisk(s) {
  // The box's free space is the admin's concern; members only see their clips.
  if (!s || !s.disk_total || !me?.is_admin) { $('disk').hidden = true; return; }
  const used = 1 - s.disk_free / s.disk_total;
  $('disk').hidden = false;
  $('diskBar').style.width = Math.min(100, used * 100).toFixed(1) + '%';
  $('diskTxt').textContent = fmtBytes(s.disk_free) + ' free';
  $('disk').classList.toggle('warn', used > 0.8);
  $('disk').classList.toggle('crit', used > 0.92);
}

function paintTitle() {
  const acts = $('topActs');
  acts.innerHTML = '';
  if (!ws) {
    $('ttl').textContent = 'Workspaces';
    $('ttlSub').textContent = spaces.length ? `${spaces.length}` : '';
    const b = document.createElement('button');
    b.className = 'act pri sm'; b.textContent = '+ New workspace';
    b.onclick = newWorkspace;
    acts.appendChild(b);
    return;
  }
  $('ttl').textContent = { rlib:'Reels · Library', create:'Reels · Create',
    reels:'Reels · Clips', ipics:'Images · Pictures', images:'Images · Create & edit',
    iresults:'Images · Results' }[tab] || 'Workspace';
  $('ttlSub').textContent = wsName;
  const ren = document.createElement('button');
  ren.className = 'act ghost sm'; ren.textContent = 'Rename';
  ren.onclick = renameCurrent;
  acts.appendChild(ren);
}

$('wswBtn').addEventListener('click', (e) => {
  e.stopPropagation();
  const open = $('wsw').classList.contains('open');
  closeMenus();
  if (open) return;
  $('wswPop').innerHTML =
    '<div class="hd">Switch to</div>' +
    spaces.map(w => `<button data-go="${w.id}" class="${w.id === ws ? 'sel' : ''}">
        <span class="grow trunc">${esc(w.name)}</span>
        <span class="sub mono faint">${w.clips}</span></button>`).join('') +
    '<hr><button data-new="1">+ New workspace</button>' +
    '<button data-all="1">All workspaces</button>';
  $('wsw').classList.add('open');
});
$('wswPop').addEventListener('click', (e) => {
  const go = e.target.closest('[data-go]'), nw = e.target.closest('[data-new]'),
        all = e.target.closest('[data-all]');
  closeMenus();
  if (go) openWorkspace(go.dataset.go);
  else if (nw) newWorkspace();
  else if (all) showWorkspaces();
});

for (const id of ['nav', 'nav2']) {
  $(id).addEventListener('click', (e) => {
    const a = e.target.closest('[data-t]'); if (a) setTab(a.dataset.t);
  });
}

/* ═══════════════════════════════ workspaces ══════════════════════════════ */

async function loadWorkspaces() { spaces = (await api('api/workspaces')).workspaces; }

function drawWorkspaces() {
  $('firstRun').hidden = spaces.length > 0;
  $('wsGrid').innerHTML = spaces.map(w => `
    <div class="wscard" data-ws="${w.id}" tabindex="0" role="button">
      <div class="hd"><div class="nm">${esc(w.name)}</div>
        <div class="acts">
          <button class="ico sm" data-act="rename" data-id="${w.id}" title="Rename">✎</button>
          <button class="ico sm rm" data-act="delete" data-id="${w.id}" title="Delete">✕</button>
        </div></div>
      <div class="n">${w.clips}<small>clip${w.clips === 1 ? '' : 's'}</small></div>
      <div class="tags">
        ${w.busy   ? `<span class="chip w">${w.busy} working</span>` : ''}
        ${w.ready  ? `<span class="chip d">${w.ready} ready</span>` : ''}
        ${w.failed ? `<span class="chip f">${w.failed} failed</span>` : ''}
        ${!w.clips ? '<span class="chip g">empty</span>' : ''}
      </div></div>`).join('') +
    `<div class="wscard new" data-act="new" tabindex="0" role="button">
       <div class="plus">+</div><div class="lbl">New workspace</div></div>`;
}

async function newWorkspace() {
  const name = await ask({ title: 'New workspace', value: '',
    placeholder: 'A client, a batch, a month…',
    why: 'Only you can see it. Nothing is created for you until you name it.',
    yes: 'Create' });
  if (!name || !name.trim()) return;
  try {
    const r = await api('api/workspaces', 'POST', { name: name.trim() });
    await loadWorkspaces();
    drawWorkspaces(); paintTitle();
    toast(`“${name.trim()}” created`, { kind: 'ok' });
    openWorkspace(r.id);
  } catch (e) { oops(e); }
}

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
  const card = e.target.closest('.wscard[data-ws]');
  if (card) openWorkspace(card.dataset.ws);
});
$('wsGrid').addEventListener('keydown', (e) => {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const t = e.target.closest('.wscard'); if (!t) return;
  e.preventDefault(); t.click();
});

function showWorkspaces() {
  ws = null; filter = ''; page = 0; query = ''; picked.clear();
  $('viewWorkspace').hidden = true; $('viewWs').hidden = false;
  $('disk').hidden = true;
  drawWorkspaces(); paintRail(); paintTitle(); schedule();
}

function openWorkspace(id) {
  const w = spaces.find(x => x.id === id);
  if (!w) return showWorkspaces();
  ws = id; wsName = w.name; filter = ''; page = 0; query = '';
  // Every per-workspace list starts at the top again, and the template belongs
  // to the workspace now, so none of it may carry over from the last one.
  batchPage = 0; genPage = 0; tplInfo = null;
  LIB.images.page = 0; LIB.voiceovers.page = 0;
  LIB.images.picked.clear(); LIB.voiceovers.picked.clear();
  picked.clear(); $('q').value = '';
  $('dropWs').textContent = w.name;
  $('viewWs').hidden = true; $('viewWorkspace').hidden = false;
  $('list').innerHTML = ''; $('gens').innerHTML = '';
  stats = {};
  setTab(tab);
}

/* ══════════════════════════════ section shell ════════════════════════════ */

function setTab(t) {
  tab = t;
  $('tabLibrary').hidden   = t !== 'rlib';
  $('tabCreate').hidden    = t !== 'create';
  $('tabReels').hidden     = t !== 'reels';
  $('tabPics').hidden      = t !== 'ipics';
  $('tabImages').hidden    = t !== 'images';
  $('tabIResults').hidden  = t !== 'iresults';
  paintRail(); paintTitle();
  if (t === 'create')  { refreshGoogle(); refreshGenerations(); refreshBatches();
                         refreshTemplate(); refreshPlan(); }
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

function drawModels() {
  if (!models.length) {
    $('modelCards').innerHTML =
      '<div class="empty" style="grid-column:1/-1"><b>No models available</b>'
      + 'The catalogue in <code>app/models.json</code> is empty or every entry is disabled.</div>';
    return;
  }
  $('modelCards').innerHTML = models.map(m => `
    <div class="model ${model && m.id === model.id ? 'sel' : ''}" data-m="${m.id}"
         tabindex="0" role="button">
      <div class="nm">${esc(m.label)}</div>
      <div class="price">${usd(m.usd_per_second)}<small>/sec</small></div>
      <div class="blurb">${esc(m.blurb || '')}</div>
      <div class="caps">
        ${m.audio ? '<span class="chip d">audio</span>' : '<span class="chip g">silent</span>'}
        ${m.supports_image ? '<span class="chip g">photo → video</span>' : ''}
        ${m.resolutions.length ? `<span class="chip g">${esc(m.resolutions.join(' / '))}</span>`
                               : '<span class="chip g">model decides</span>'}
        ${/preview/.test(m.id) ? '<span class="chip w">preview</span>' : ''}
      </div></div>`).join('');
  syncOptions();
}
$('modelCards').addEventListener('click', (e) => {
  const c = e.target.closest('[data-m]'); if (!c) return;
  model = models.find(m => m.id === c.dataset.m);
  drawModels();
});
$('modelCards').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.target.closest('[data-m]')?.click(); }
});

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
  $('optDur').hidden = !model.durations.length;
  $('optRes').hidden = !model.resolutions.length;
  $('optAsp').hidden = !model.aspect_ratios.length;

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
  updateCost();
}

function eachCost() {
  if (!model) return null;
  // A model that fixes its own length has no duration to read, so price it on
  // max_seconds — the same basis the server uses.
  const secs = Number($('dur').value)
            || model.durations[model.durations.length - 1]
            || model.max_seconds || 8;
  return (model.usd_per_second + ($('audio').checked ? model.audio_surcharge : 0)) * secs;
}

function updateCost() {
  const each = eachCost();
  if (each == null) { $('costVal').textContent = '—'; return; }
  if (genMode === 'batch') {
    // The number that actually leaves your account, not the per-clip one — a
    // batch is where this stops being pocket change.
    const n = plan ? plan.count : 0;
    $('costVal').textContent = usd(each * n);
    $('costVal').nextElementSibling.textContent = n
      ? `your cost · ${n} × ${usd(each)}` : 'your cost';
    return;
  }
  $('costVal').textContent = usd(each);
  $('costVal').nextElementSibling.textContent = 'your cost';
}
['dur','res','asp'].forEach(id => $(id).addEventListener('change', () => {
  updateCost(); if (genMode === 'batch') refreshPlan();
}));
$('audio').addEventListener('change', () => {
  updateCost();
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
  } catch { /* transient; the poller comes back */ }
}
function syncGo() {
  const linked = !!(google && google.linked) && !!model;
  const pairs = genMode === 'batch' ? (plan ? plan.count : 0) : 1;
  const ready = linked && pairs > 0;
  $('go').disabled = !ready;
  $('go').title = !linked ? 'Link a Google Cloud account first'
                : !pairs ? 'Nothing to pair yet' : '';
  $('go').innerHTML = genMode === 'batch'
    ? `Start batch${pairs ? ` (${pairs})` : ''}`
    : 'Generate <kbd style="opacity:.65">⏎</kbd>';
}

function clearRef() {
  refPhoto = null;
  $('refThumb').hidden = true; $('clearPhoto').hidden = true;
  $('refLabel').textContent = 'No reference photo';
}
$('clearPhoto').addEventListener('click', clearRef);

$('pickPhoto').addEventListener('click', async () => {
  try { await loadPhotos(); } catch (e) { return oops(e); }
  if (!photos.length) {
    toast('No photos in this workspace yet', { body: 'Add some under Library → Photos first.' });
    return;
  }
  openPicker('Choose a reference photo',
    `<div class="photos">${photos.map(p => `
       <div class="photo" data-p="${p.id}">
         <img loading="lazy" src="api/library/photos/${p.id}/file" alt="">
         <div class="cap">${esc(p.filename)}</div></div>`).join('')}</div>`,
    (el) => {
      const c = el.closest('[data-p]'); if (!c) return false;
      refPhoto = photos.find(p => p.id === c.dataset.p);
      $('refThumb').src = `api/library/photos/${refPhoto.id}/file`;
      $('refThumb').hidden = false; $('clearPhoto').hidden = false;
      $('refLabel').textContent = refPhoto.filename;
      return true;
    });
});

$('fromTexts').addEventListener('click', async () => {
  try { await loadTexts(); } catch (e) { return oops(e); }
  if (!texts.length) {
    toast('No voice-overs yet', { body: 'Add some under Library → Voice-overs.' });
    return;
  }
  openPicker('Use a voice-over',
    `<div class="texts">${texts.map(t => `
       <div class="text" data-t="${t.id}" style="cursor:pointer">
         <div class="b">${esc(t.body)}</div>
         <div class="r"><span class="chip ${
           t.status === 'used' ? 'd' : t.status === 'failed' ? 'f' : 'g'
         }">${esc(t.status || 'unused')}</span></div></div>`).join('')}</div>`,
    (el) => {
      const c = el.closest('[data-t]'); if (!c) return false;
      $('prompt').value = texts.find(t => t.id === c.dataset.t).body;
      return true;
    });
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
    const r = await api('api/generations', 'POST', {
      workspace_id: ws, model_id: model.id, prompt: promptText,
      duration_seconds: Number($('dur').value),
      resolution: $('res').value, aspect_ratio: $('asp').value,
      generate_audio: $('audio').checked, auto_caption: $('autocap').checked,
      asset_id: refPhoto ? refPhoto.id : null,
    });
    toast('Generation queued', { body: `${model.label} · about ${usd(r.est_cost_usd)}`, kind: 'work' });
    refreshGenerations();
  } catch (e) {
    $('genErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { $('go').innerHTML = 'Generate <kbd style="opacity:.65">⏎</kbd>'; syncGo(); }
}
$('go').addEventListener('click', () => (genMode === 'batch' ? startBatch() : generate()));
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

function setGenMode(m) {
  genMode = m;
  for (const b of $('genModes').children) b.classList.toggle('sel', b.dataset.g === m);
  $('modeSingle').hidden = m !== 'single';
  $('modeBatch').hidden = m !== 'batch';
  if (m === 'batch') { refreshTemplate(); refreshPlan(); }
  else { updateCost(); syncGo(); }
}
$('genModes').addEventListener('click', (e) => {
  const b = e.target.closest('[data-g]'); if (b) setGenMode(b.dataset.g);
});
$('pairSrc').addEventListener('click', (e) => {
  const b = e.target.closest('[data-src]'); if (!b) return;
  pairSrc = b.dataset.src;
  for (const x of $('pairSrc').children) x.classList.toggle('sel', x.dataset.src === pairSrc);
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
  if (genMode !== 'batch' || !ws) { updateCost(); syncGo(); return; }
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
  updateCost(); syncGo();
}

async function startBatch() {
  if ($('go').disabled) return;
  $('genErr').textContent = '';
  const n = plan ? plan.count : 0;
  const ok = await ask({
    title: `Generate ${n} clip${n === 1 ? '' : 's'}?`,
    yes: `Start · about ${usd((eachCost() || 0) * n)}`,
    why: `Each pair is one Veo call billed to your own project. It runs in the `
       + `background — you can close this tab and it carries on.` });
  if (!ok) return;

  const b = $('go');
  b.disabled = true; b.textContent = 'Queueing…';
  try {
    const r = await api('api/batches', 'POST', batchBody());
    LIB.images.picked.clear(); LIB.voiceovers.picked.clear();
    toast(`${r.count} pair${r.count === 1 ? '' : 's'} queued`, { kind: 'work',
      body: `About ${usd(r.est_cost_usd)}. Progress is under Batches — it keeps `
          + 'running whether or not this tab is open.' });
    refreshBatches(); refreshGenerations(); refreshPlan();
  } catch (e) {
    $('genErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { b.disabled = false; syncGo(); }
}

/** Shared pager for the short lists in Create. Renders nothing for one page. */
function drawPager(el, page, total, per, attr) {
  const pages = Math.ceil(total / per);
  if (pages <= 1) { el.innerHTML = total ? `${total} in total` : ''; return; }
  el.innerHTML =
    `<button class="act sm" data-${attr}="${page - 1}" ${page === 0 ? 'disabled' : ''}>‹</button>`
    + `<span style="margin:0 10px">page ${page + 1} of ${pages} · ${total} total</span>`
    + `<button class="act sm" data-${attr}="${page + 1}" ${page >= pages - 1 ? 'disabled' : ''}>›</button>`;
}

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
  $('batchHead').hidden = !d.total;
  drawPager($('batchPager'), batchPage, d.total || 0, BATCH_PER, 'bp');
  const pct = (n, total) => (total ? (n / total * 100).toFixed(2) : 0) + '%';
  $('batches').innerHTML = list.map(b => {
    const state = !b.finished ? `<span class="chip w"><i class="spin"></i>${b.working} working</span>`
      : b.failed ? `<span class="chip f">${b.failed} failed</span>`
                 : '<span class="chip d">complete</span>';
    return `<div class="batch">
      <div class="hd">
        <span class="nm">${b.total} pair${b.total === 1 ? '' : 's'}</span>
        ${state}
        <span class="m">${b.done} done · ${usd(b.est_cost_usd)}</span>
        <div class="grow"></div>
        ${b.failed ? `<button class="act sm" data-bretry="${b.batch_id}">Retry ${b.failed}</button>` : ''}
        ${!b.finished ? `<button class="act sm dgr" data-bcancel="${b.batch_id}">Cancel queued</button>` : ''}
      </div>
      <div class="bar">
        <i class="ok" style="width:${pct(b.done, b.total)}"></i>
        <i class="no" style="width:${pct(b.failed, b.total)}"></i>
        <i class="go" style="width:${pct(b.working, b.total)}"></i>
      </div></div>`;
  }).join('');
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

async function refreshGenerations() {
  if (!ws || tab !== 'create') return;
  let d;
  try { d = await api('api/generations?' + q({ limit: GEN_PER, offset: genPage * GEN_PER })); }
  catch { return; }
  const last = Math.max(0, Math.ceil((d.total || 0) / GEN_PER) - 1);
  if (genPage > last) { genPage = last; return refreshGenerations(); }
  genBusy = d.generations.some(g => GEN_BUSY.includes(g.status));
  $('spend').textContent = d.spend_usd ? `${usd(d.spend_usd)} spent here` : '';
  drawPager($('gensPager'), genPage, d.total || 0, GEN_PER, 'gp');
  if (!d.generations.length) {
    $('gens').innerHTML = '<div class="empty"><b>Nothing generated here yet</b>'
      + 'Describe a reel above and it will show up in this list.</div>';
    return;
  }
  $('gens').innerHTML = d.generations.map(g => {
    const busy = GEN_BUSY.includes(g.status);
    const cls = g.status === 'done' ? 'd' : g.status === 'failed' ? 'f' : busy ? 'w' : 'g';
    const bits = [g.model_id.replace('-generate-preview','').replace('-generate-001',''),
                  `${g.duration_seconds}s`, g.resolution, g.aspect_ratio,
                  g.generate_audio ? 'audio' : 'silent',
                  g.est_cost_usd ? usd(g.est_cost_usd) : ''].filter(Boolean);
    return `<div class="gen ${g.status === 'failed' ? 'errr' : ''}">
      ${g.job_id && g.has_poster ? `<img class="thumb" loading="lazy" src="api/jobs/${g.job_id}/poster" alt="">`
                                 : '<div class="thumb ph">✦</div>'}
      <div class="mid">
        <div class="p">${esc(g.prompt_text || '')}</div>
        <div class="m">${g.error
          ? `<span class="e">${esc(g.error)}</span>${g.error_hint ? ` <span class="h">${esc(g.error_hint)}</span>` : ''}`
          : esc(bits.join(' · '))}</div>
      </div>
      <div class="right">
        <span class="chip ${cls}">${GEN_LABEL[g.status] || g.status}</span>
        ${g.status === 'failed' ? `<button class="ico" data-retry="${g.id}" title="Try again">↻</button>` : ''}
        <button class="ico rm" data-del="${g.id}" title="Remove">✕</button>
      </div></div>`;
  }).join('');
}

$('gens').addEventListener('click', async (e) => {
  const r = e.target.closest('[data-retry]');
  const d = e.target.closest('[data-del]');
  try {
    if (r) { await api(`api/generations/${r.dataset.retry}/retry`, 'POST'); toast('Retrying', { kind: 'work' }); }
    else if (d) await api(`api/generations/${d.dataset.del}`, 'DELETE');
    else return;
    refreshGenerations();
  } catch (ex) { oops(ex); }
});

/* ════════════════════════════════ library ═══════════════════════════════ */

$('libTabs').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-l]'); if (!b) return;
  libTab = b.dataset.l;
  for (const x of $('libTabs').children) x.classList.toggle('sel', x.dataset.l === libTab);
  $('libPhotos').hidden = libTab !== 'photos';
  $('libTexts').hidden  = libTab !== 'texts';
  loadLibrary();
});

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
async function loadPhotos() { photos = (await api('api/library/photos?' + q({ limit: 200 }))).photos; }
async function loadTexts() { texts = (await api('api/library/voiceovers?' + q({ limit: 200 }))).voiceovers; }

function drawLibFilters(name, el) {
  const L = LIB[name], c = L.counts || {};
  const n = (k) => (k === '' ? (c.total || 0) : (c[k] || 0));
  el.innerHTML = LIB_FILTERS.map(([k, label]) =>
    `<button class="${k === L.status ? 'sel' : ''}" data-k="${k}">${label}<em>${n(k)}</em></button>`
  ).join('');
}

function drawLibPager(name, el) {
  const L = LIB[name], pages = Math.ceil(L.total / L.per);
  if (pages <= 1) {
    el.innerHTML = L.total ? `${L.total} in this view` : '';
    return;
  }
  el.innerHTML =
    `<button class="act sm" data-lp="${L.page - 1}" ${L.page === 0 ? 'disabled' : ''}>‹</button>`
    + `<span style="margin:0 10px">page ${L.page + 1} of ${pages} · ${L.total} total</span>`
    + `<button class="act sm" data-lp="${L.page + 1}" ${L.page >= pages - 1 ? 'disabled' : ''}>›</button>`;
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
  const gridHtml = L.rows.length ? L.rows.map(p => `
    <div class="photo ${L.picked.has(p.id) ? 'on' : ''} ${p.status === 'failed' ? 'isfailed' : ''}"
         data-p="${p.id}" title="${esc(p.filename)}">
      <div class="pick">✓</div>
      <div class="st ${esc(p.status || 'unused')}" title="${esc(p.status || 'unused')}"></div>
      <img loading="lazy" src="api/library/photos/${p.id}/file" alt="">
      <button data-del="${p.id}" title="Delete">✕</button>
      <div class="cap">${p.width}×${p.height}</div>
    </div>`).join('')
    : `<div class="empty" style="grid-column:1/-1"><b>${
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
  const card = e.target.closest('[data-p]');
  if (!card) return;
  const id = card.dataset.p;
  LIB.images.picked.has(id) ? LIB.images.picked.delete(id) : LIB.images.picked.add(id);
  card.classList.toggle('on', LIB.images.picked.has(id));
  paintLibSel('images', 'imgSel', 'imgSelCnt', 'imgNone');
  refreshPlan();
});

/* ---- voice-overs ---- */

function drawVoiceovers() {
  const L = LIB.voiceovers;
  $('cTexts').textContent = L.counts.total || '';
  drawLibFilters('voiceovers', $('voFilters'));
  $('voList').innerHTML = L.rows.length ? L.rows.map(t => {
    const st = t.status || 'unused';
    const chip = st === 'used' ? 'd' : st === 'failed' ? 'f' : 'g';
    return `<div class="vo ${L.picked.has(t.id) ? 'on' : ''} ${st === 'failed' ? 'isfailed' : ''}"
                 data-v="${t.id}">
      <label class="tick"><input type="checkbox" ${L.picked.has(t.id) ? 'checked' : ''}
             aria-label="Select"></label>
      <div class="mid">
        <div class="b">${esc(t.body)}</div>
        <div class="m">${t.last_error
          ? `<span class="e">${esc(t.last_error)}</span>`
          : `${t.body.length} characters`}</div>
      </div>
      <div class="right">
        <span class="chip ${chip}">${esc(st)}</span>
        <button class="ico" data-edit="${t.id}" title="Edit">✎</button>
        <button class="ico rm" data-del="${t.id}" title="Delete">✕</button>
      </div></div>`;
  }).join('')
    : `<div class="empty"><b>${L.status ? 'Nothing ' + L.status : 'No voice-overs yet'}</b>${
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
      box.closest('.vo').classList.toggle('on', box.checked);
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
function openPicker(title, html, onPick) {
  $('pickTitle').textContent = title;
  $('pickBody').innerHTML = html;
  pickHandler = onPick;
  openModal('pickModal');
}
$('pickBody').addEventListener('click', (e) => {
  if (pickHandler && pickHandler(e.target)) { pickHandler = null; closeModal('pickModal'); }
});
$('pickCancel').addEventListener('click', () => { pickHandler = null; closeModal('pickModal'); });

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
    $('upTxt').firstElementChild.textContent = `uploading ${done} of ${total}`;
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
  // Six cells, not five, and that is deliberate: six divides into the 1, 2, 3
  // and 6 column layouts this grid falls back to, so no width leaves a hole.
  const cells = [
    ['',    s.total || 0,            'clips'],
    ['on',  s.busy || 0,             s.eta_seconds ? `working · ~${fmtDur(s.eta_seconds)}` : 'working'],
    ['rdy', s.pending_download || 0, 'ready'],
    ['bad', s.failed || 0,           'failed'],
    ['',    fmtBytes(s.out_bytes),   'rendered'],
    ['',    s.avg_render ? `${s.avg_render.toFixed(0)}s` : '—', 'avg render'],
  ];
  $('stats').innerHTML = cells.map(([c, v, l]) =>
    `<div class="stat ${c}"><b>${v}</b><i>${esc(l)}</i></div>`).join('');
}

function drawFilters(s) {
  const n = { '': s.total || 0, busy: s.busy || 0, ready: s.pending_download || 0,
              done: s.done || 0, failed: s.failed || 0 };
  $('filters').innerHTML = FILTERS.map(([k, l]) =>
    `<button class="${k === filter ? 'sel' : ''}" data-k="${k}">${l}<em>${n[k]}</em></button>`).join('');
}
$('filters').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-k]'); if (!b) return;
  filter = b.dataset.k; page = 0; refreshClips();
});

/* ---- sort ---- */
$('sortMenu').querySelector('.pop').innerHTML =
  '<div class="hd">Sort by</div>' +
  SORTS.map(([k, l]) => `<button data-s="${k}">${l}</button>`).join('');
$('sortBtn').addEventListener('click', (e) => {
  e.stopPropagation();
  const open = $('sortMenu').classList.contains('open');
  closeMenus(); if (!open) $('sortMenu').classList.add('open');
});
$('sortMenu').addEventListener('click', (e) => {
  const b = e.target.closest('[data-s]'); if (!b) return;
  sort = b.dataset.s; page = 0; closeMenus();
  $('sortBtn').textContent = (SORTS.find(s => s[0] === sort)[1]) + ' ▾';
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

function row(j, idx) {
  const busy = BUSY.includes(j.status);
  const cls = j.status === 'done' ? 'd' : j.status === 'failed' ? 'f' : busy ? 'w' : 'g';
  const el = document.createElement('div');
  el.className = 'job' + (j.downloaded_at ? ' gone' : '') + (j.status === 'failed' ? ' errr' : '')
               + (picked.has(j.id) ? ' picked' : '');
  const bits = [];
  if (j.width) bits.push(`${j.width}×${j.height}`);
  if (j.duration) bits.push(`${j.duration.toFixed(1)}s`);
  if (j.caption_count) bits.push(`${j.caption_count} captions`);
  if (j.edited_at) bits.push('edited');
  if (j.out_bytes) bits.push(fmtBytes(j.out_bytes));

  el.innerHTML =
    `<label class="tick"><input type="checkbox" ${picked.has(j.id) ? 'checked' : ''}
        aria-label="Select"></label>`
    + (j.has_poster ? `<img class="thumb" loading="lazy" src="api/jobs/${j.id}/poster" alt="">`
                    : '<div class="thumb ph">▦</div>')
    + '<div class="mid"><div class="nm2"></div><div class="mt"></div></div>'
    + `<div class="right"><span class="chip ${cls}">${busy ? '<i class="spin"></i>' : ''}${LABEL[j.status] || j.status}</span></div>`;

  el.querySelector('.nm2').textContent = j.filename;
  const mt = el.querySelector('.mt');
  if (j.error) { const s = document.createElement('span'); s.className = 'e'; s.textContent = j.error; mt.appendChild(s); }
  else mt.textContent = bits.join(' · ');

  const box = el.querySelector('input');
  box.addEventListener('click', (ev) => {
    ev.stopPropagation();
    // Shift-click selects the run between here and the last one you touched —
    // the single most useful thing in any list of 300.
    if (ev.shiftKey && lastRow !== null) {
      const [a, b] = [Math.min(lastRow, idx), Math.max(lastRow, idx)];
      const on = box.checked;
      for (let i = a; i <= b; i++) on ? picked.add(jobsOnPage[i].id) : picked.delete(jobsOnPage[i].id);
      drawList();
    } else {
      box.checked ? picked.add(j.id) : picked.delete(j.id);
      el.classList.toggle('picked', box.checked);
    }
    lastRow = idx;
    paintSel();
  });

  const right = el.querySelector('.right');
  // Editable whenever the words that built it were kept — including a clip that
  // failed to render, where correcting the transcript is the repair.
  if (j.has_words && !busy) {
    const ed = document.createElement('button');
    ed.className = 'ico'; ed.title = 'Edit captions'; ed.textContent = '✎';
    ed.onclick = () => openCapEditor(j); right.appendChild(ed);
  }
  if (j.status === 'done') {
    const pv = document.createElement('button');
    pv.className = 'ico'; pv.title = 'Preview'; pv.textContent = '▶';
    pv.onclick = () => openPreview(j); right.appendChild(pv);
    const dl = document.createElement('a');
    dl.className = 'ico dl' + (j.downloaded_at ? ' got' : '');
    dl.textContent = j.downloaded_at ? '✓ got it' : '↓ Download';
    if (!j.downloaded_at) {
      dl.href = `api/jobs/${j.id}/download`; dl.setAttribute('download', '');
      dl.onclick = () => setTimeout(refreshClips, 900);
    }
    right.appendChild(dl);
  }
  const rm = document.createElement('button');
  rm.className = 'ico rm'; rm.title = 'Remove'; rm.textContent = '✕';
  rm.onclick = async () => {
    if (!await ask({ title: 'Remove this clip?', why: j.filename, danger: true, yes: 'Remove' })) return;
    try { await api('api/jobs/' + j.id, 'DELETE'); picked.delete(j.id); paintSel(); refreshClips(); }
    catch (e) { oops(e); }
  };
  right.appendChild(rm);
  return el;
}

function drawPager(total) {
  const pages = Math.ceil(total / PER_PAGE), p = $('pager');
  if (pages <= 1) { p.innerHTML = ''; return; }
  const want = new Set([0, pages - 1, page, page - 1, page + 1]);
  if (page <= 2) [1, 2, 3].forEach(i => want.add(i));
  if (page >= pages - 3) [pages - 2, pages - 3, pages - 4].forEach(i => want.add(i));
  const nums = [...want].filter(i => i >= 0 && i < pages).sort((a, b) => a - b);
  let html = `<button data-p="${page - 1}" ${page === 0 ? 'disabled' : ''}>‹</button>`, last = -1;
  for (const i of nums) {
    if (i - last > 1) html += '<span class="gap">…</span>';
    html += `<button data-p="${i}" class="${i === page ? 'sel' : ''}">${i + 1}</button>`;
    last = i;
  }
  html += `<button data-p="${page + 1}" ${page >= pages - 1 ? 'disabled' : ''}>›</button>`;
  p.innerHTML = html;
}

let listData = { jobs: [], total: 0, offset: 0 };

function drawList() {
  const list = $('list'), data = listData;
  jobsOnPage = data.jobs;
  if (!data.jobs.length) {
    list.innerHTML = `<div class="empty"><b>${query ? 'No matches' : 'Nothing here'}</b>${
      query ? `Nothing in this workspace matches “${esc(query)}”.`
            : filter ? 'Nothing in this view — try All.'
                     : 'Drop clips above, or make one in Create.'}</div>`;
    $('pager').innerHTML = ''; $('foot').textContent = '';
    return;
  }
  const frag = document.createDocumentFragment();
  data.jobs.forEach((j, i) => frag.appendChild(row(j, i)));
  list.replaceChildren(frag);
  drawPager(data.total);
  const from = data.offset + 1, to = data.offset + data.jobs.length;
  $('foot').textContent = data.total > PER_PAGE
    ? `${from}–${to} of ${data.total}` : `${data.total} clip${data.total === 1 ? '' : 's'}`;
}

function skeleton() {
  $('list').innerHTML = Array.from({ length: 4 }, () => `
    <div class="job"><span></span><div class="thumb skel"></div>
      <div class="mid"><div class="skel" style="height:12px;width:44%"></div>
        <div class="skel" style="height:9px;width:26%;margin-top:7px"></div></div>
      <div class="right"><div class="skel" style="height:20px;width:62px"></div></div></div>`).join('');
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
    drawStats(s); drawFilters(s); paintDisk(s); paintRail();
    drawList(); paintSel();

    const all = s.done || 0, fresh = s.pending_download || 0;
    const z = $('zip'), zn = $('zipNew');
    z.textContent = !all ? '↓ Download all'
                  : fresh ? `↓ Download all (${all})`
                          : `↓ Download all again (${all})`;
    z.dataset.all = String(all); z.dataset.fresh = String(fresh);
    z.href = 'api/download.zip?' + q({ scope: 'all' });
    z.classList.toggle('off', !all);

    zn.hidden = !(fresh && fresh < all);
    zn.textContent = `↓ New only (${fresh})`;
    zn.href = 'api/download.zip?' + q({ scope: 'new' });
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
  window.scrollTo({ top: 0, behavior: 'smooth' });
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
  $('mv').src = `api/jobs/${j.id}/preview`;
  $('mn').textContent = j.filename;
  // Same rule as the row's button: once a clip is collected this stops being a
  // way to collect it. Otherwise the preview is a back door around the very
  // thing that greying the row out promised.
  $('mEdit').hidden = !j.has_words;
  const d = $('md');
  d.classList.toggle('got', !!j.downloaded_at);
  d.textContent = j.downloaded_at ? '✓ got it' : '↓ Download';
  if (j.downloaded_at) {
    d.removeAttribute('href'); d.removeAttribute('download'); d.onclick = null;
  } else {
    d.href = `api/jobs/${j.id}/download`; d.setAttribute('download', '');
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
    x.title = 'Remove this word'; x.textContent = '✕';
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
  btn.disabled = true; btn.textContent = 'Sending…';
  try {
    await api(`api/jobs/${capJob.id}/recaption`, 'POST', { words: capWords });
    capWas = JSON.stringify(capWords);     // saved, so closing has nothing to discard
    await closeCapEditor(true);
    toast('Re-rendering with your edits', { kind: 'work',
      body: `${n} words · no transcription, so this costs only the render` });
    refreshClips(); nudge();
  } catch (e) {
    $('capErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { btn.disabled = false; btn.textContent = 'Re-render'; }
});

/* ════════════════════════════════ password ══════════════════════════════ */

let forced = false;
function openPasswordModal(force) {
  forced = !!force;
  $('pwTitle').textContent = force ? 'Choose your password' : 'Change password';
  $('pwWhy').textContent = force
    ? 'Your account was made with a starting password. Pick your own before carrying on.' : '';
  $('pwWhy').hidden = !force;
  $('curWrap').hidden = force;
  $('pwCancel').hidden = force;
  $('pwErr').textContent = ''; $('np').value = ''; $('cur').value = '';
  openModal('pwModal');
  setTimeout(() => $('np').focus(), 40);
}
$('pwSave').addEventListener('click', async () => {
  try {
    await api('api/me/password', 'POST', { current: $('cur').value, new: $('np').value });
    closeModal('pwModal');
    forced = false;
    toast('Password changed', { kind: 'ok' });
  } catch (e) { $('pwErr').textContent = e.message; }
});
$('np').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('pwSave').click(); });
$('pwCancel').addEventListener('click', () => closeModal('pwModal'));
$('pwBtn').addEventListener('click', () => { closeMenus(); openPasswordModal(false); });

/* ═════════════════════════════ command palette ══════════════════════════ */

let cmds = [], cmdAt = 0;

function commands() {
  const out = [];
  if (ws) {
    out.push({ g: 'Reels', t: 'Library', gl: '▤', run: () => setTab('rlib') });
    out.push({ g: 'Reels', t: 'Create', gl: '✦', run: () => setTab('create') });
    out.push({ g: 'Reels', t: 'Clips', gl: '▶', run: () => setTab('reels') });
    out.push({ g: 'Images', t: 'Pictures', gl: '▤', run: () => setTab('ipics') });
    out.push({ g: 'Images', t: 'Create & edit', gl: '✦', run: () => setTab('images') });
    out.push({ g: 'Images', t: 'Results', gl: '◨', run: () => setTab('iresults') });
  }
  out.push({ g: 'Go', t: 'All workspaces', gl: '⌂', run: showWorkspaces });
  for (const w of spaces) {
    if (w.id === ws) continue;
    out.push({ g: 'Workspaces', t: w.name, gl: '◆', sub: `${w.clips} clips`,
               run: () => openWorkspace(w.id) });
  }
  out.push({ g: 'Do', t: 'New workspace', gl: '+', sub: 'N', run: newWorkspace });
  if (ws) {
    out.push({ g: 'Do', t: 'Upload clips', gl: '↑', sub: 'U',
               run: () => { setTab('reels'); $('picker').click(); } });
    out.push({ g: 'Do', t: 'Download all', gl: '↓', sub: 'D',
               run: () => { setTab('reels'); $('zip').click(); } });
    out.push({ g: 'Do', t: 'Rename this workspace', gl: '✎', run: renameCurrent });
  }
  out.push({ g: 'Account', t: 'Google Cloud settings', gl: '☁', run: () => location.href = 'settings' });
  if (me?.is_admin) out.push({ g: 'Account', t: 'Manage people', gl: '☰', run: () => location.href = 'admin' });
  out.push({ g: 'Account', t: 'Change password', gl: '✳', run: () => openPasswordModal(false) });
  out.push({ g: 'Account', t: 'Keyboard shortcuts', gl: '⌨', sub: '?', run: () => openModal('keysModal') });
  out.push({ g: 'Account', t: 'Sign out', gl: '⏻', run: signOut });
  return out;
}

function drawCmds() {
  const term = $('cmdQ').value.trim().toLowerCase();
  cmds = commands().filter(c => !term || (c.t + ' ' + c.g).toLowerCase().includes(term));
  cmdAt = Math.min(cmdAt, Math.max(0, cmds.length - 1));
  let html = '', group = null;
  cmds.forEach((c, i) => {
    if (c.g !== group) { group = c.g; html += `<div class="eyebrow cmdgrp">${esc(c.g)}</div>`; }
    html += `<div class="cmd ${i === cmdAt ? 'on' : ''}" data-i="${i}">
      <span class="gl">${c.gl}</span><span class="grow trunc">${esc(c.t)}</span>
      ${c.sub ? `<span class="sub">${esc(c.sub)}</span>` : ''}</div>`;
  });
  $('cmdList').innerHTML = html || '<div class="empty" style="padding:28px">Nothing matches</div>';
  $('cmdList').querySelector('.cmd.on')?.scrollIntoView({ block: 'nearest' });
}
function openPalette() {
  cmdAt = 0; $('cmdQ').value = '';
  openModal('palette'); drawCmds();
  setTimeout(() => $('cmdQ').focus(), 40);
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
    topModal() === 'palette' ? closeModal('palette') : openPalette();
    return;
  }
  if (e.key === 'Escape') {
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

function closeMenus() { $$('.menu').forEach(m => m.classList.remove('open')); }
for (const id of ['userMenu','rmMenu']) {
  $(id).querySelector('button').addEventListener('click', (e) => {
    e.stopPropagation();
    const open = $(id).classList.contains('open');
    closeMenus();
    if (!open) $(id).classList.add('open');
  });
}
document.addEventListener('click', closeMenus);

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
    busy = genBusy || batchBusy;
    // A long batch is the one thing here that runs for an hour, so its progress
    // and its effect on the libraries have to keep arriving without a reload.
    fn = () => Promise.all([refreshGenerations(), refreshBatches()])
                 .then(() => { if (genMode === 'batch') refreshPlan(); });
  }
  else if (ws && (tab === 'rlib' || tab === 'ipics')) { return; }  // on-demand only
  else if (ws)                     { return; }
  else                             { busy = spaces.some(w => w.busy); }
  timer = setTimeout(() => { Promise.resolve(fn()).finally(schedule); }, busy ? 2500 : 12000);
}

async function refreshWorkspaces() {
  try { await loadWorkspaces(); if (!ws) { drawWorkspaces(); paintTitle(); } } catch { /* transient */ }
}

// A tab left open overnight used to poll all night for nobody.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { clearTimeout(timer); return; }
  // Coming back to a tab that has been hidden for an hour: pull everything
  // fresh rather than waiting for the next tick.
  if (ws && tab === 'reels') refreshClips();
  else if (ws && (tab === 'iresults' || tab === 'images')) { busy = imgBusy; fn = refreshImages; }
  else if (ws && tab === 'create') { refreshGenerations(); refreshBatches(); refreshPlan(); }
  else if (!ws) refreshWorkspaces();
  schedule();
});

/* ════════════════════════════════ start ════════════════════════════════ */

(async function start() {
  try {
    me = await api('api/me');
    const who = me.name || me.email;
    $('userName').textContent = who;
    $('userAv').textContent = (who[0] || '·').toUpperCase();
    $('userEmail').textContent = me.email;
    if (me.is_admin) $('adminLink').hidden = false;
    if (!MAC) $('cmdHint').firstElementChild.textContent = '^';
    if (me.must_change) openPasswordModal(true);
    await loadWorkspaces();
    showWorkspaces();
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
      '<div class="empty" style="grid-column:1/-1"><b>No image models available</b>'
      + 'Nothing in <code>app/models.json</code> is marked <code>kind: image</code>.</div>';
    return;
  }
  $('imgModelCards').innerHTML = imgModels.map(m => `
    <div class="model ${imgModel && m.id === imgModel.id ? 'sel' : ''}" data-im="${m.id}"
         tabindex="0" role="button">
      <div class="nm">${esc(m.label)}</div>
      <div class="price">${usd(m.usd_per_image)}<small>/image</small></div>
      <div class="blurb">${esc(m.blurb || '')}</div>
      <div class="caps"><span class="chip g">edits + makes</span>
        <span class="chip g">${esc(m.resolutions.join(' / '))}</span></div>
    </div>`).join('');
  const fill = (el, vals, keep) => {
    el.innerHTML = vals.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    if (keep && vals.includes(keep)) el.value = keep;
  };
  fill($('imgAsp'), imgModel.aspect_ratios, $('imgAsp').value || '9:16');
  fill($('imgSize'), imgModel.resolutions, $('imgSize').value || '1K');
  fill($('imgThink'), ['MINIMAL', 'LOW', 'MEDIUM', 'HIGH'], $('imgThink').value || 'MINIMAL');
  paintImgCost();
}

$('imgModelCards').addEventListener('click', (e) => {
  const c = e.target.closest('[data-im]'); if (!c) return;
  imgModel = imgModels.find(m => m.id === c.dataset.im);
  drawImageModels();
});

$('imgModes').addEventListener('click', (e) => {
  const b = e.target.closest('[data-i]'); if (!b) return;
  imgMode = b.dataset.i;
  for (const x of $('imgModes').children) x.classList.toggle('sel', x.dataset.i === imgMode);
  paintImgSource();
});

function paintImgSource() {
  const n = LIB.images.picked.size;
  const editing = imgMode === 'edit';
  $('imgSourceNote').hidden = !editing;
  $('cImgSel').textContent = editing && n ? n : '';
  $('imgPromptLabel').textContent = editing ? 'What should change?' : 'Describe the picture';
  $('imgPrompt').placeholder = editing
    ? 'Make the lighting warm golden hour. Keep everything else identical.'
    : 'A woman in her 40s in a sunlit kitchen, shot on a phone, natural light…';
  $('imgSourceText').innerHTML = n
    ? `<b>${n} picture${n === 1 ? '' : 's'} ticked.</b> One instruction is applied to each, `
      + 'and every result lands in the Library as a new picture — the originals are untouched.'
    : '<b>Nothing ticked yet.</b> Tick the pictures to edit under Library → Images, '
      + 'then come back — or switch to “From a description”.';
  paintImgCost();
}

function paintImgCost() {
  if (!imgModel) { $('imgCostVal').textContent = '—'; return; }
  const n = imgMode === 'edit' ? LIB.images.picked.size : 1;
  $('imgCostVal').textContent = usd((imgModel.usd_per_image || 0) * n);
  $('imgCostVal').nextElementSibling.textContent =
    n > 1 ? `your cost · ${n} × ${usd(imgModel.usd_per_image)}` : 'your cost';
  const ready = !!(google && google.linked) && !!imgModel
                && (imgMode === 'text' || LIB.images.picked.size > 0);
  $('imgGo').disabled = !ready;
  $('imgGo').textContent = imgMode === 'edit' && n > 1 ? `Edit ${n} pictures` : 'Generate';
}

on('imgGoPick', 'click', () => { setTab('ipics'); });

on('imgGo', 'click', async () => {
  if ($('imgGo').disabled) return;
  const prompt = $('imgPrompt').value.trim();
  $('imgErr').textContent = '';
  if (!prompt) { $('imgErr').textContent = 'Say what to make, or what to change.'; return; }
  const n = imgMode === 'edit' ? LIB.images.picked.size : 1;
  if (!await ask({ title: `Generate ${n} image${n === 1 ? '' : 's'}?`,
                   yes: `Start · about ${usd((imgModel.usd_per_image || 0) * n)}`,
                   why: 'Each one is a call billed to your own Google project. '
                      + 'Results appear in the Library.' })) return;
  const b = $('imgGo');
  b.disabled = true; b.textContent = 'Queueing…';
  try {
    const body = { workspace_id: ws, model_id: imgModel.id, prompt,
                   aspect_ratio: $('imgAsp').value, image_size: $('imgSize').value,
                   thinking_level: $('imgThink').value };
    if (imgMode === 'edit') body.source_ids = [...LIB.images.picked];
    const r = await api('api/images', 'POST', body);
    toast(`${r.queued} queued`, { kind: 'work',
      body: `About ${usd(r.est_cost_usd)}. They appear under Results, and in your `
          + 'pictures, as they finish.' });
    LIB.images.picked.clear();
    refreshImages(); paintImgSource();
  } catch (e) {
    $('imgErr').textContent = e.message + (e.hint ? ` — ${e.hint}` : '');
    oops(e);
  } finally { b.disabled = false; paintImgCost(); }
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

async function refreshImages() {
  // Both image tabs want this: Results for the list, Create & edit for the
  // progress bar underneath the composer.
  if (!ws || (tab !== 'iresults' && tab !== 'images')) return;
  let d;
  try { d = await api('api/images?' + q({ limit: IMG_PER, offset: imgPage * IMG_PER })); }
  catch { return; }
  imgBusy = (d.working || 0) > 0;
  imgRows = d.images || [];
  paintImgProgress(d.batch);
  $('nImg').textContent = d.total || '';
  const spend = d.spend_usd ? `${usd(d.spend_usd)} spent here` : '';
  $('imgSpend').textContent = spend;
  $('imgSpend2').textContent = spend;
  drawPager($('imgPager2'), imgPage, d.total || 0, IMG_PER, 'ip');
  const failed = imgRows.filter(g => g.status === 'failed').length;
  $('imgRetryAll').hidden = !failed;
  $('imgRetryAll').textContent = `↻ Retry all failed`;
  if (!d.images.length) {
    $('imgList').innerHTML = '<div class="empty"><b>Nothing made here yet</b>'
      + 'Tick pictures in the Library and edit them, or describe one from scratch.</div>';
    return;
  }
  $('imgList').innerHTML = d.images.map(g => {
    const busy = g.status === 'queued' || g.status === 'working';
    const cls = g.status === 'done' ? 'd' : g.status === 'failed' ? 'f' : 'w';
    return `<div class="gen ${g.status === 'failed' ? 'errr' : ''}">
      ${g.asset_id ? `<img class="thumb" loading="lazy" src="api/library/photos/${g.asset_id}/file" alt="">`
                   : '<div class="thumb ph">◨</div>'}
      <div class="mid">
        <div class="p">${esc(g.prompt_text || '')}</div>
        <div class="m">${g.error
          ? `<span class="e">${esc(g.error)}</span>${g.error_hint ? ` <span class="h">${esc(g.error_hint)}</span>` : ''}`
          : esc([g.source_asset_id ? 'edit' : 'from text', g.aspect_ratio, g.image_size,
                 usd(g.est_cost_usd)].join(' · '))}</div>
      </div>
      <div class="right">
        <span class="chip ${cls}">${busy ? '<i class="spin"></i>' : ''}${esc(g.status)}</span>
        ${g.asset_id ? `<button class="ico" data-icmp="${g.id}" title="Before and after">⇄</button>` : ''}
        ${g.asset_id ? `<a class="ico dl" href="api/library/photos/${g.asset_id}/file"
             download="picture-${g.id}.jpg" title="Download">↓</a>` : ''}
        ${g.status === 'failed' ? `<button class="ico" data-iretry="${g.id}" title="Try again">↻</button>` : ''}
        <button class="ico rm" data-idel="${g.id}" title="Remove from this list">✕</button>
      </div></div>`;
  }).join('');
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
on('picEditAI', 'click', () => {
  imgMode = 'edit';
  for (const x of $('imgModes').children) x.classList.toggle('sel', x.dataset.i === 'edit');
  setTab('images');
  setTimeout(() => $('imgPrompt').focus(), 40);
});
on('imgEditAI', 'click', () => {
  imgMode = 'edit';
  for (const x of $('imgModes').children) x.classList.toggle('sel', x.dataset.i === 'edit');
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
    $('cmpWhy').textContent = 'The picture that went in, and what came back. '
      + 'The original is untouched — this is a new picture beside it.';
  } else {
    // Made from a description: there is no "before", and pretending otherwise
    // with an empty box would just look broken.
    fig.hidden = true; $('cmpDlA').hidden = true;
    $('cmpWhy').textContent = 'Made from a description, so there is nothing to '
      + 'compare it against.';
  }
  $('cmpMeta').textContent = [g.aspect_ratio, g.image_size, usd(g.est_cost_usd)]
    .filter(Boolean).join(' · ');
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
