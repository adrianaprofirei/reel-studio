'use strict';
/* ============================================================================
   Shared UI primitives — icons, toasts, dialogs, modal plumbing, the sidebar.
   ----------------------------------------------------------------------------
   Loaded by every page, so none of them ever has to reach for alert(),
   confirm() or prompt(). Those three freeze the page, cannot be styled, cannot
   hold more than one line of explanation, and are the single loudest signal
   that nobody finished the front end.

   The markup for the dialog and the toast rail is injected from here, so a page
   gets both by loading the file and nothing else.

   Icons are Lucide's, inlined: one 24px grid, 2px strokes, currentColor. Static
   markup writes <i data-ic="name"></i> and hydrate() fills it in; generated
   markup calls UI.ic(name, size).
   ========================================================================= */

(function () {

const ICONS = {
  settings: "<path d=\"M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z\"/><circle cx=\"12\" cy=\"12\" r=\"3\"/>",
  menu: "<line x1=\"4\" x2=\"20\" y1=\"12\" y2=\"12\"/><line x1=\"4\" x2=\"20\" y1=\"6\" y2=\"6\"/><line x1=\"4\" x2=\"20\" y1=\"18\" y2=\"18\"/>",
  arrow_left: "<path d=\"m12 19-7-7 7-7\"/><path d=\"M19 12H5\"/>",
  arrow_right: "<path d=\"M5 12h14\"/><path d=\"m12 5 7 7-7 7\"/>",
  users: "<path d=\"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2\"/><circle cx=\"9\" cy=\"7\" r=\"4\"/><path d=\"M22 21v-2a4 4 0 0 0-3-3.87\"/><path d=\"M16 3.13a4 4 0 0 1 0 7.75\"/>",
  folder: "<path d=\"M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z\"/>",
  circle: "<circle cx=\"12\" cy=\"12\" r=\"9\"/>",
  eye: "<path d=\"M2.06 12.35a1 1 0 0 1 0-.7 10.75 10.75 0 0 1 19.88 0 1 1 0 0 1 0 .7 10.75 10.75 0 0 1-19.88 0\"/><circle cx=\"12\" cy=\"12\" r=\"3\"/>",
  play: "<polygon points=\"6 3 20 12 6 21 6 3\" fill=\"currentColor\"/>",
  download: "<path d=\"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4\"/><polyline points=\"7 10 12 15 17 10\"/><line x1=\"12\" x2=\"12\" y1=\"15\" y2=\"3\"/>",
  x: "<path d=\"M18 6 6 18\"/><path d=\"m6 6 12 12\"/>",
  check: "<path d=\"M20 6 9 17l-5-5\"/>",
  check_circle: "<circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"m9 12 2 2 4-4\"/>",
  alert: "<path d=\"m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3\"/><path d=\"M12 9v4\"/><path d=\"M12 17h.01\"/>",
  x_circle: "<circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"m15 9-6 6\"/><path d=\"m9 9 6 6\"/>",
  ban: "<circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"m4.9 4.9 14.2 14.2\"/>",
  clock: "<circle cx=\"12\" cy=\"12\" r=\"10\"/><polyline points=\"12 6 12 12 16 14\"/>",
  sparkles: "<path d=\"M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z\"/><path d=\"M20 3v4\"/><path d=\"M22 5h-4\"/>",
  film: "<rect width=\"18\" height=\"18\" x=\"3\" y=\"3\" rx=\"2\"/><path d=\"M7 3v18\"/><path d=\"M3 7.5h4\"/><path d=\"M3 12h18\"/><path d=\"M3 16.5h4\"/><path d=\"M17 3v18\"/><path d=\"M17 7.5h4\"/><path d=\"M17 16.5h4\"/>",
  image: "<rect width=\"18\" height=\"18\" x=\"3\" y=\"3\" rx=\"2\" ry=\"2\"/><circle cx=\"9\" cy=\"9\" r=\"2\"/><path d=\"m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21\"/>",
  grid: "<rect width=\"7\" height=\"7\" x=\"3\" y=\"3\" rx=\"1\"/><rect width=\"7\" height=\"7\" x=\"14\" y=\"3\" rx=\"1\"/><rect width=\"7\" height=\"7\" x=\"14\" y=\"14\" rx=\"1\"/><rect width=\"7\" height=\"7\" x=\"3\" y=\"14\" rx=\"1\"/>",
  list: "<path d=\"M3 12h.01\"/><path d=\"M3 18h.01\"/><path d=\"M3 6h.01\"/><path d=\"M8 12h13\"/><path d=\"M8 18h13\"/><path d=\"M8 6h13\"/>",
  upload: "<path d=\"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4\"/><polyline points=\"17 8 12 3 7 8\"/><line x1=\"12\" x2=\"12\" y1=\"3\" y2=\"15\"/>",
  search: "<circle cx=\"11\" cy=\"11\" r=\"8\"/><path d=\"m21 21-4.3-4.3\"/>",
  chevron_down: "<path d=\"m6 9 6 6 6-6\"/>",
  chevron_up: "<path d=\"m18 15-6-6-6 6\"/>",
  chevron_right: "<path d=\"m9 18 6-6-6-6\"/>",
  chevron_left: "<path d=\"m15 18-6-6 6-6\"/>",
  plus: "<path d=\"M5 12h14\"/><path d=\"M12 5v14\"/>",
  trash: "<path d=\"M3 6h18\"/><path d=\"M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6\"/><path d=\"M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2\"/>",
  pencil: "<path d=\"M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z\"/><path d=\"m15 5 4 4\"/>",
  retry: "<path d=\"M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8\"/><path d=\"M21 3v5h-5\"/>",
  scissors: "<circle cx=\"6\" cy=\"6\" r=\"3\"/><path d=\"M8.12 8.12 12 12\"/><path d=\"M20 4 8.12 15.88\"/><circle cx=\"6\" cy=\"18\" r=\"3\"/><path d=\"M14.8 14.8 20 20\"/>",
  arrow_up: "<path d=\"m5 12 7-7 7 7\"/><path d=\"M12 19V5\"/>",
  arrow_down: "<path d=\"M12 5v14\"/><path d=\"m19 12-7 7-7-7\"/>",
  grip: "<circle cx=\"9\" cy=\"12\" r=\"1\"/><circle cx=\"9\" cy=\"5\" r=\"1\"/><circle cx=\"9\" cy=\"19\" r=\"1\"/><circle cx=\"15\" cy=\"12\" r=\"1\"/><circle cx=\"15\" cy=\"5\" r=\"1\"/><circle cx=\"15\" cy=\"19\" r=\"1\"/>",
  mic: "<path d=\"M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z\"/><path d=\"M19 10v2a7 7 0 0 1-14 0v-2\"/><line x1=\"12\" x2=\"12\" y1=\"19\" y2=\"22\"/>",
  volume: "<path d=\"M11 4.702a.705.705 0 0 0-1.203-.498L6.413 7.587A1.4 1.4 0 0 1 5.416 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.416a1.4 1.4 0 0 1 .997.413l3.383 3.384A.705.705 0 0 0 11 19.298z\"/><path d=\"M16 9a5 5 0 0 1 0 6\"/><path d=\"M19.364 18.364a9 9 0 0 0 0-12.728\"/>",
  cloud: "<path d=\"M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z\"/>",
  command: "<path d=\"M15 6v12a3 3 0 1 0 3-3H6a3 3 0 1 0 3 3V6a3 3 0 1 0-3 3h12a3 3 0 1 0-3-3\"/>",
  sliders: "<line x1=\"21\" x2=\"14\" y1=\"4\" y2=\"4\"/><line x1=\"10\" x2=\"3\" y1=\"4\" y2=\"4\"/><line x1=\"21\" x2=\"12\" y1=\"12\" y2=\"12\"/><line x1=\"8\" x2=\"3\" y1=\"12\" y2=\"12\"/><line x1=\"21\" x2=\"16\" y1=\"20\" y2=\"20\"/><line x1=\"12\" x2=\"3\" y1=\"20\" y2=\"20\"/><line x1=\"14\" x2=\"14\" y1=\"2\" y2=\"6\"/><line x1=\"8\" x2=\"8\" y1=\"10\" y2=\"14\"/><line x1=\"16\" x2=\"16\" y1=\"18\" y2=\"22\"/>",
  layers: "<path d=\"m12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83Z\"/><path d=\"m22 17.65-9.17 4.16a2 2 0 0 1-1.66 0L2 17.65\"/><path d=\"m22 12.65-9.17 4.16a2 2 0 0 1-1.66 0L2 12.65\"/>",
  user: "<path d=\"M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2\"/><circle cx=\"12\" cy=\"7\" r=\"4\"/>",
  flask: "<path d=\"M10 2v7.527a2 2 0 0 1-.211.896L4.72 20.55a1 1 0 0 0 .9 1.45h12.76a1 1 0 0 0 .9-1.45l-5.069-10.127A2 2 0 0 1 14 9.527V2\"/><path d=\"M8.5 2h7\"/><path d=\"M7 16h10\"/>",
  panel_left: "<rect width=\"18\" height=\"18\" x=\"3\" y=\"3\" rx=\"2\"/><path d=\"M9 3v18\"/>",
  zap: "<path d=\"M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z\"/>",
  home: "<path d=\"M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8\"/><path d=\"M3 10a2 2 0 0 1 .709-1.528l7-5.999a2 2 0 0 1 2.582 0l7 5.999A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z\"/>",
  merge: "<path d=\"m8 6 4-4 4 4\"/><path d=\"M12 2v10.3a4 4 0 0 1-1.172 2.872L4 22\"/><path d=\"m20 22-5-5\"/>",
  captions: "<rect width=\"18\" height=\"14\" x=\"3\" y=\"5\" rx=\"2\" ry=\"2\"/><path d=\"M7 15h4M15 15h2M7 11h2M13 11h4\"/>",
  split: "<path d=\"M16 3h5v5\"/><path d=\"M8 3H3v5\"/><path d=\"M12 22v-8.3a4 4 0 0 0-1.172-2.872L3 3\"/><path d=\"m15 9 6-6\"/>",
  key: "<path d=\"M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z\"/><circle cx=\"16.5\" cy=\"7.5\" r=\".5\" fill=\"currentColor\"/>",
  logout: "<path d=\"M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4\"/><polyline points=\"16 17 21 12 16 7\"/><line x1=\"21\" x2=\"9\" y1=\"12\" y2=\"12\"/>",
  loader: "<path d=\"M21 12a9 9 0 1 1-6.219-8.56\"/>",
  dollar: "<line x1=\"12\" x2=\"12\" y1=\"2\" y2=\"22\"/><path d=\"M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6\"/>",
  info: "<circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"M12 16v-4\"/><path d=\"M12 8h.01\"/>",
  copy: "<rect width=\"14\" height=\"14\" x=\"8\" y=\"8\" rx=\"2\" ry=\"2\"/><path d=\"M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2\"/>",
  link: "<path d=\"M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71\"/><path d=\"M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71\"/>",
  moon: "<path d=\"M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z\"/>",
  maximize: "<path d=\"M8 3H5a2 2 0 0 0-2 2v3\"/><path d=\"M21 8V5a2 2 0 0 0-2-2h-3\"/><path d=\"M3 16v3a2 2 0 0 0 2 2h3\"/><path d=\"M16 21h3a2 2 0 0 0 2-2v-3\"/>",
};

function ic(name, size = 16, cls = '') {
  const body = ICONS[name];
  if (!body) return '';
  return `<svg class="ic${cls ? ' ' + cls : ''}" width="${size}" height="${size}" viewBox="0 0 24 24"`
    + ' fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"'
    + ` stroke-linejoin="round" aria-hidden="true" focusable="false">${body}</svg>`;
}

/** Fill in every <i data-ic="name" data-s="16"> under root that is still empty. */
function hydrate(root = document) {
  for (const el of root.querySelectorAll('i[data-ic]')) {
    if (el.firstElementChild) continue;
    el.innerHTML = ic(el.dataset.ic, Number(el.dataset.s) || 16, el.dataset.spin ? 'spin' : '');
  }
}

const el = (html) => { const d = document.createElement('div'); d.innerHTML = html.trim(); return d.firstElementChild; };

/* ------------------------------- markup -------------------------------- */

if (!document.getElementById('toasts')) {
  document.body.appendChild(el('<div id="toasts" aria-live="polite"></div>'));
}
if (!document.getElementById('dlg')) {
  document.body.appendChild(el(`
    <div class="back" id="dlg" role="dialog" aria-modal="true" aria-labelledby="dlgTitle">
      <div class="modal" style="max-width:480px">
        <div class="m-h"><div class="grow">
          <h2 id="dlgTitle"></h2>
          <p id="dlgWhy"></p>
        </div></div>
        <div class="m-b" id="dlgBody">
          <div id="dlgFieldWrap" hidden>
            <input type="text" class="inp" id="dlgInput" autocomplete="off">
            <textarea class="ta" id="dlgArea" rows="7" hidden></textarea>
          </div>
          <div class="errline" id="dlgErr"></div>
        </div>
        <div class="m-f"><span class="spacer"></span>
          <button class="btn btn-sec" type="button" id="dlgNo">Cancel</button>
          <button class="btn btn-pri" type="button" id="dlgYes">OK</button></div>
      </div>
    </div>`));
}

const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

hydrate();

/* ------------------------------- toasts -------------------------------- */

const TOAST_ICON = { ok: 'check_circle', bad: 'x_circle', work: 'loader' };

function toast(title, opts = {}) {
  const { body = '', kind = '', ms = kind === 'bad' ? 9000 : 4200 } = opts;
  const cls = kind === 'bad' ? 'err' : kind;
  const t = el(`<div class="toast ${cls}" role="${kind === 'bad' ? 'alert' : 'status'}">
      ${ic(TOAST_ICON[kind] || 'info', 16, kind === 'work' ? 'spin' : '')}
      <div class="tt"><div class="t"></div>${body ? '<div class="m"></div>' : ''}</div>
      <button class="x" type="button" aria-label="Dismiss">${ic('x', 14)}</button></div>`);
  t.querySelector('.t').textContent = title;
  if (body) t.querySelector('.m').textContent = body;
  const kill = () => {
    if (!t.isConnected) return;
    t.classList.add('out');
    setTimeout(() => t.remove(), 170);
  };
  t.querySelector('.x').onclick = kill;
  $('toasts').appendChild(t);
  if (ms) setTimeout(kill, ms);
  return kill;
}

/* --------------------------- modal plumbing ---------------------------- */

const stack = [];
let lastFocus = null;

const FOCUSABLE = 'a[href],button:not(:disabled),input:not([type=hidden]):not(:disabled),'
  + 'select:not(:disabled),textarea:not(:disabled),[tabindex]:not([tabindex="-1"]),[contenteditable]';
const focusables = (box) => $$(FOCUSABLE, box)
  .filter(x => !x.hidden && x.getClientRects().length && getComputedStyle(x).visibility !== 'hidden');
const boxOf = (id) => $(id)?.querySelector('.modal');

function openModal(id) {
  if (!stack.length) lastFocus = document.activeElement;
  if (!stack.includes(id)) stack.push(id);
  $(id).classList.add('on');
  document.documentElement.classList.add('locked');
  // Whatever opened this may focus a field of its own a moment later; only when
  // nothing did does focus move to the first control, so Tab starts inside.
  setTimeout(() => {
    const box = boxOf(id);
    if (!box || topModal() !== id || box.contains(document.activeElement)) return;
    const f = focusables(box);
    (f[0] || box).focus({ preventScroll: true });
  }, 80);
}
function closeModal(id) {
  const i = stack.indexOf(id);
  if (i >= 0) stack.splice(i, 1);
  $(id).classList.remove('on');
  if (!stack.length) {
    document.documentElement.classList.remove('locked');
    if (lastFocus) { try { lastFocus.focus({ preventScroll: true }); } catch {} lastFocus = null; }
  }
}
const topModal = () => stack[stack.length - 1] || null;

/* Focus stays inside whatever is on top — otherwise Tab walks off into the
   page behind the overlay, which is disorienting and fails every audit. */
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Tab' || !stack.length) return;
  const box = boxOf(topModal());
  if (!box) return;
  const f = focusables(box);
  if (!f.length) { e.preventDefault(); return; }
  const first = f[0], last = f[f.length - 1];
  if (!box.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
  else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});

/* ------------------------------- dialogs ------------------------------- */

let resolveDlg = null;

/**
 * ask({title, why, value, multiline, yes, no, danger, placeholder})
 *   value undefined -> a confirm, resolves true / false
 *   value a string  -> a prompt,  resolves the string / null
 */
function ask(opts = {}) {
  const { title = '', why = '', value, multiline = false,
          yes = 'OK', no = 'Cancel', danger = false, placeholder = '' } = opts;
  const asking = value !== undefined;
  $('dlgTitle').textContent = title;
  $('dlgWhy').textContent = why;
  $('dlgWhy').hidden = !why;
  $('dlgErr').textContent = '';
  $('dlgBody').hidden = !asking;
  $('dlgFieldWrap').hidden = !asking;
  $('dlgInput').hidden = !asking || multiline;
  $('dlgArea').hidden = !asking || !multiline;
  $('dlg').querySelector('.modal').style.maxWidth = multiline ? '640px' : '480px';
  const field = multiline ? $('dlgArea') : $('dlgInput');
  if (asking) { field.value = value; field.placeholder = placeholder; }
  $('dlgYes').textContent = yes;
  $('dlgYes').className = 'btn ' + (danger ? 'btn-bad-s' : 'btn-pri');
  $('dlgNo').textContent = no;
  openModal('dlg');
  setTimeout(() => { (asking ? field : $('dlgYes')).focus(); if (asking) field.select?.(); }, 40);

  return new Promise((resolve) => {
    resolveDlg = (ok) => {
      resolveDlg = null;
      closeModal('dlg');
      resolve(asking ? (ok ? field.value : null) : ok);
    };
  });
}

$('dlgYes').addEventListener('click', () => resolveDlg && resolveDlg(true));
$('dlgNo').addEventListener('click', () => resolveDlg && resolveDlg(false));
$('dlg').addEventListener('click', (e) => { if (e.target === $('dlg') && resolveDlg) resolveDlg(false); });
$('dlgInput').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); resolveDlg && resolveDlg(true); }
});
$('dlgArea').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); resolveDlg && resolveDlg(true); }
});

/* Escape closes the dialog first, before any page-level meaning of Escape. */
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && topModal() === 'dlg' && resolveDlg) {
    e.stopPropagation(); e.preventDefault();
    resolveDlg(false);
  }
}, true);

/* ------------------------------- sidebar ------------------------------- */
/* Collapsed to icons by choice (remembered), and always below 1100px, where a
   252px sidebar would take a quarter of the screen. Below 640px it is not shown
   at all: the page header carries a Menu button instead. */

const side = document.querySelector('.side');
if (side) {
  const narrow = window.matchMedia('(max-width: 1100px)');
  const KEY = 'captions.sidebar';
  const btn = $('sideCol');
  const paint = () => {
    let col = false;
    try { col = localStorage.getItem(KEY) === 'col'; } catch {}
    const on = col || narrow.matches;
    side.classList.toggle('col', on);
    if (btn) {
      btn.hidden = narrow.matches;
      btn.setAttribute('aria-expanded', String(!on));
      btn.setAttribute('aria-label', on ? 'Expand the sidebar' : 'Collapse the sidebar');
      btn.title = btn.getAttribute('aria-label');
    }
  };
  if (btn) btn.addEventListener('click', () => {
    const col = !side.classList.contains('col');
    try { localStorage.setItem(KEY, col ? 'col' : 'open'); } catch {}
    paint();
  });
  narrow.addEventListener?.('change', paint);
  paint();
}

/* ----------------------------- account pages ---------------------------- */
/* Settings and People are pages of their own, outside the app's script. They
   carry the same sidebar, whose links reopen the app at a page (./#clips and
   so on); this wires what the app's script would: the account menu, the phone
   sheet, backdrop clicks, Escape and the search shortcut. The app never calls
   it, because it wires all of that itself. */

function shell(me) {
  if (!/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent)) {
    for (const k of $$('kbd.mod')) k.textContent = 'Ctrl';
    for (const k of $$('kbd .mod')) k.textContent = 'Ctrl ';
  }
  const who = me.name || me.email || '';
  const set = (id, v) => { const n = $(id); if (n) n.textContent = v; };
  set('userName', who);
  set('userAv', (who.trim()[0] || '·').toUpperCase());
  set('userRole', me.is_admin ? 'Admin' : 'Member');
  set('userEmail', me.email || '');
  for (const id of ['adminLink', 'shAdmin']) if ($(id)) $(id).hidden = !me.is_admin;

  const menu = $('userMenu'), tog = $('userBtn');
  const items = () => $$('.pop-i', menu).filter(x => x.offsetParent);
  const shut = (refocus) => {
    if (!menu || !menu.classList.contains('open')) return false;
    menu.classList.remove('open');
    tog.setAttribute('aria-expanded', 'false');
    if (refocus) tog.focus();
    return true;
  };
  if (menu && tog) {
    tog.addEventListener('click', (e) => {
      const open = !menu.classList.contains('open');
      menu.classList.toggle('open', open);
      tog.setAttribute('aria-expanded', String(open));
      if (open && e.detail === 0) items()[0]?.focus();   // opened from the keyboard
    });
    document.addEventListener('click', (e) => { if (!menu.contains(e.target)) shut(false); });
    menu.addEventListener('keydown', (e) => {
      if (!menu.classList.contains('open') || (e.key !== 'ArrowDown' && e.key !== 'ArrowUp')) return;
      const l = items(); if (!l.length) return;
      e.preventDefault();
      const i = l.indexOf(document.activeElement);
      l[(i + (e.key === 'ArrowDown' ? 1 : -1) + l.length) % l.length].focus();
    });
  }
  for (const b of $$('[data-out]')) b.addEventListener('click', async () => {
    await fetch('api/logout', { method: 'POST' }).catch(() => {});
    location.href = 'login';
  });
  if ($('mMenu')) $('mMenu').addEventListener('click', () => openModal('navSheet'));
  for (const b of $$('.back')) b.addEventListener('click', (e) => {
    if (e.target === b && b.id !== 'dlg') closeModal(b.id);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      const top = topModal();
      if (top && top !== 'dlg') { e.preventDefault(); closeModal(top); }
      else if (!top) shut(true);
      return;
    }
    // The palette lives in the app: ⌘K from here opens it there.
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k' && !topModal()) {
      e.preventDefault();
      location.href = './#search';
    }
  });
}

window.UI = { toast, ask, openModal, closeModal, topModal, stack, ic, hydrate, shell };

})();
