'use strict';
/* ============================================================================
   Shared UI primitives — toasts, dialogs, modal plumbing.
   ----------------------------------------------------------------------------
   Loaded by every page, so none of them ever has to reach for alert(),
   confirm() or prompt(). Those three freeze the page, cannot be styled, cannot
   hold more than one line of explanation, and are the single loudest signal
   that nobody finished the front end.

   The markup for the dialog and the toast rail is injected from here, so a page
   gets both by loading the file and nothing else.
   ========================================================================= */

(function () {

const el = (html) => { const d = document.createElement('div'); d.innerHTML = html.trim(); return d.firstElementChild; };

/* ------------------------------- markup -------------------------------- */

if (!document.getElementById('toasts')) {
  document.body.appendChild(el('<div id="toasts"></div>'));
}
if (!document.getElementById('dlg')) {
  document.body.appendChild(el(`
    <div class="modal" id="dlg" role="dialog" aria-modal="true" aria-labelledby="dlgTitle">
      <div class="box">
        <h2 id="dlgTitle"></h2>
        <p class="why" id="dlgWhy"></p>
        <div id="dlgFieldWrap" hidden>
          <input type="text" id="dlgInput" autocomplete="off">
          <textarea id="dlgArea" hidden style="min-height:150px"></textarea>
        </div>
        <div class="err" id="dlgErr"></div>
        <div class="foot"><div class="grow"></div>
          <button class="act" id="dlgNo">Cancel</button>
          <button class="act pri" id="dlgYes">OK</button></div>
      </div>
    </div>`));
}

const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/* ------------------------------- toasts -------------------------------- */

function toast(title, opts = {}) {
  const { body = '', kind = '', ms = kind === 'bad' ? 9000 : 4200 } = opts;
  const t = el(`<div class="toast ${kind}">
      <div class="grow"><div class="t"></div>${body ? '<div class="m"></div>' : ''}</div>
      <button class="x" aria-label="Dismiss">✕</button></div>`);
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

function openModal(id) {
  if (!stack.length) lastFocus = document.activeElement;
  if (!stack.includes(id)) stack.push(id);
  $(id).classList.add('on');
}
function closeModal(id) {
  const i = stack.indexOf(id);
  if (i >= 0) stack.splice(i, 1);
  $(id).classList.remove('on');
  if (!stack.length && lastFocus) { try { lastFocus.focus(); } catch {} lastFocus = null; }
}
const topModal = () => stack[stack.length - 1] || null;

/* Focus stays inside whatever is on top — otherwise Tab walks off into the
   page behind the overlay, which is disorienting and fails every audit. */
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Tab' || !stack.length) return;
  const box = $(topModal())?.querySelector('.box');
  if (!box) return;
  const f = $$('a[href],button:not(:disabled),input:not([type=hidden]),select,textarea,[tabindex]:not([tabindex="-1"])', box)
    .filter(x => x.offsetParent !== null && !x.hidden);
  if (!f.length) return;
  const first = f[0], last = f[f.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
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
  $('dlgFieldWrap').hidden = !asking;
  $('dlgInput').hidden = !asking || multiline;
  $('dlgArea').hidden = !asking || !multiline;
  const field = multiline ? $('dlgArea') : $('dlgInput');
  if (asking) { field.value = value; field.placeholder = placeholder; }
  $('dlgYes').textContent = yes;
  $('dlgYes').classList.toggle('dgr', danger);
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

window.UI = { toast, ask, openModal, closeModal, topModal, stack };

})();
