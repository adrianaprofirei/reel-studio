// Runs the Code-node source outside n8n against a synthetic Whisper response,
// so styling and timing bugs surface here instead of in a rendered video.
//   docker run --rm -v "$PWD:/w" -w /w --entrypoint node \
//     docker.n8n.io/n8nio/n8n:2.31.7 workflow/test-ass.js

const fs = require('fs');

const SPEECH = [
  ['So', 0.20, 0.38], ['here', 0.38, 0.62], ['is', 0.62, 0.76], ['the', 0.76, 0.90],
  ['thing', 0.90, 1.28], ['nobody', 1.40, 1.92], ['tells', 1.92, 2.24], ['you.', 2.24, 2.58],
  ['I', 3.10, 3.24], ['spent', 3.24, 3.58], ['two', 3.58, 3.80], ['years', 3.80, 4.22],
  ['doing', 4.22, 4.56], ['it', 4.56, 4.68], ['wrong.', 4.68, 5.12],
  ['And', 5.60, 5.82], ['the', 5.82, 5.94], ['fix', 5.94, 6.30], ['took', 6.30, 6.60],
  ['me', 6.60, 6.74], ['about', 6.74, 7.10], ['ten', 7.10, 7.36], ['minutes.', 7.36, 8.00],
  ['Watch', 8.40, 8.78], ['this.', 8.78, 9.20],
];

function run(width, height, transcript, jobExtra = {}) {
  const src = fs.readFileSync('workflow/ass-generator.js', 'utf8');
  const job = {
    job_id: 'a1b2c3d4e5f60718', filename: 'clip.mp4',
    width, height, burn_url: 'http://x/burn', fail_url: 'http://x/fail',
    ...jobExtra,
  };
  const $ = () => ({ first: () => ({ json: { body: job } }) });
  const $input = { first: () => ({ json: transcript }) };
  return new Function('$', '$input', src)($, $input)[0].json;
}

// A re-render: the words ride in the webhook body, "Re-render?" sent the item
// straight to this node, and $input is therefore the raw webhook item rather
// than a Whisper response.
function rerun(width, height, editedWords) {
  const body = { job_id: 'a1b2c3d4e5f60718', filename: 'clip.mp4',
                 width, height, words: editedWords };
  return run(width, height, { headers: {}, params: {}, query: {}, body },
             { words: editedWords });
}

// A re-render in a given style, as the sidecar sends it when a clip's caption
// style is changed: the stored words and the new style, no Whisper.
function rerun1(editedWords, style) {
  const body = { job_id: 'a1b2c3d4e5f60718', filename: 'clip.mp4',
                 width: 1080, height: 1920, words: editedWords, style };
  return run(1080, 1920, { headers: {}, params: {}, query: {}, body },
             { words: editedWords, style });
}

// ------------------------------------------------------------------ assertions

let failures = 0;
const check = (label, cond, detail) => {
  if (!cond) { failures++; console.log(`  FAIL  ${label}${detail ? ' — ' + detail : ''}`); }
  else console.log(`  ok    ${label}`);
};

function parseEvents(ass) {
  const toSec = (t) => {
    const [h, m, s] = t.split(':');
    return Number(h) * 3600 + Number(m) * 60 + Number(s);
  };
  return ass.split('\n').filter((l) => l.startsWith('Dialogue:')).map((line) => {
    const f = line.slice('Dialogue: '.length).split(',');
    return { start: toSec(f[1]), end: toSec(f[2]), text: f.slice(9).join(',') };
  });
}

const words = SPEECH.map(([word, start, end]) => ({ word, start, end }));

console.log('\n=== 1080x1920, word-level timestamps ===');
const out = run(1080, 1920, { language: 'english', words, duration: 9.6 });
const ev = parseEvents(out.ass);

check('emits dialogue lines', ev.length > 0, `${ev.length} lines`);
check('reports caption_count', out.caption_count === ev.length, `${out.caption_count} vs ${ev.length}`);
check('every line has start < end', ev.every((e) => e.start < e.end));
check('no line starts before zero', ev.every((e) => e.start >= 0));
check('lines never overlap', ev.every((e, i) => i === 0 || ev[i - 1].end <= e.start + 1e-6),
  ev.map((e, i) => (i && ev[i - 1].end > e.start + 1e-6 ? `${ev[i - 1].end}>${e.start}` : null))
    .filter(Boolean).join(' '));
check('exactly one highlight per line',
  ev.every((e) => (e.text.match(/\\1c&H000AD6FF/g) || []).length === 1));
check('every spoken word appears',
  SPEECH.every(([w]) => out.ass.includes(w.toUpperCase().replace(/[.]/g, ''))));
check('never more than 3 words on screen',
  ev.every((e) => e.text.replace(/\{[^}]*\}/g, '').trim().split(/\s+/).length <= 3));
check('font size 91 at 1080 wide', out.ass.includes('Montserrat ExtraBold,91,'));
check('margin 470 from bottom at 1920 tall', /,100,100,470,1$/m.test(out.ass));
check('alignment 2 (bottom-centre)', /,1,6,2,2,100,100,470,1$/m.test(out.ass));
check('declares real PlayRes', out.ass.includes('PlayResX: 1080') && out.ass.includes('PlayResY: 1920'));
check('pops in only on group changes',
  (out.ass.match(/fscx88/g) || []).length < ev.length);

console.log('\n=== 720x1280, same clip — geometry must scale ===');
const small = run(720, 1280, { language: 'english', words, duration: 9.6 });
check('font size 60 at 720 wide', small.ass.includes('Montserrat ExtraBold,60,'));
check('margin 314 from bottom at 1280 tall', /,67,67,314,1$/m.test(small.ass));
check('same number of captions', small.caption_count === out.caption_count);

console.log('\n=== segment-only fallback (no word timestamps) ===');
const segOnly = run(1080, 1920, {
  language: 'french',
  segments: [
    { start: 0.0, end: 2.6, text: 'So here is the thing nobody tells you.' },
    { start: 3.1, end: 5.2, text: 'I spent two years doing it wrong.' },
  ],
});
const segEv = parseEvents(segOnly.ass);
check('still produces captions', segEv.length > 0, `${segEv.length} lines`);
check('fallback lines never overlap',
  segEv.every((e, i) => i === 0 || segEv[i - 1].end <= e.start + 1e-6));
check('fallback respects 3-word cap',
  segEv.every((e) => e.text.replace(/\{[^}]*\}/g, '').trim().split(/\s+/).length <= 3));

console.log('\n=== hostile input ===');
const nasty = run(1080, 1920, {
  words: [
    { word: '{weird}', start: 0.1, end: 0.5 },
    { word: 'back\\slash', start: 0.5, end: 0.9 },
    { word: 'ça', start: 0.9, end: 1.3 },
    { word: '', start: 1.3, end: 1.4 },
    { word: 'ok', start: 5.0, end: 5.4 },
  ],
});
check('escapes braces', nasty.ass.includes('\\{WEIRD\\}'));
check('escapes backslashes', nasty.ass.includes('BACK\\\\SLASH'));
check('keeps accented characters', nasty.ass.includes('ÇA'));
check('drops empty words', !/,,\s*$/m.test(nasty.ass));
check('long silence breaks the group',
  parseEvents(nasty.ass).some((e) => e.start >= 5.0));

try {
  run(1080, 1920, { words: [] });
  failures++; console.log('  FAIL  throws on an empty transcript');
} catch (e) {
  console.log('  ok    throws on an empty transcript');
}

console.log('\n=== re-render from edited words ===');

check('the first pass hands back the words it used',
  Array.isArray(out.words) && out.words.length === SPEECH.length,
  `${out.words && out.words.length} vs ${SPEECH.length}`);
check('words come back normalised to {text,start,end}',
  out.words.every((w) => typeof w.text === 'string'
    && Number.isFinite(w.start) && Number.isFinite(w.end) && w.end > w.start));

// The invariant the whole feature rests on: the two entry points share the
// grouping and the STYLE, so feeding the stored words back unedited has to
// reproduce the render exactly. If this ever fails, re-rendering has silently
// become a second implementation.
const untouched = rerun(1080, 1920, out.words);
check('unedited re-render is byte-identical to the first pass',
  untouched.ass === out.ass,
  `${untouched.ass.length} vs ${out.ass.length} chars`);
check('and reports the same caption count', untouched.caption_count === out.caption_count);

const fixed = out.words.map((w) => ({ ...w }));
fixed[5].text = 'somebody';                       // 'nobody' misheard
const corrected = rerun(1080, 1920, fixed);
check('a corrected word reaches the subtitles', corrected.ass.includes('SOMEBODY'));
check('and the old one is gone', !corrected.ass.includes('NOBODY'));
check('timings are untouched by a text edit',
  parseEvents(corrected.ass).length === parseEvents(out.ass).length);

const dropped = rerun(1080, 1920, out.words.filter((_, i) => i !== 3));
const dropEv = parseEvents(dropped.ass);
check('a deleted word regroups cleanly', dropEv.length > 0 && !dropped.ass.includes(' THE THING'));
check('deleted-word lines still never overlap',
  dropEv.every((e, i) => i === 0 || dropEv[i - 1].end <= e.start + 1e-6));

check('a re-render skips Whisper entirely',
  rerun(1080, 1920, out.words).ass === out.ass);   // no segments, no $input words

try {
  rerun(1080, 1920, [{ text: '   ', start: 0.1, end: 0.4 }]);
  failures++; console.log('  FAIL  throws when every edited word is blank');
} catch (e) {
  check('throws when every edited word is blank',
    /edited transcript/.test(e.message), e.message);
}

console.log('\n=== caption styles ===');

// Every clip made before styles existed was rendered by the generator that
// wrote classic-golden.ass. Classic is still the default, and a re-render of
// an old clip must not change how it looks.
check('classic is byte-identical to the captions made before styles existed',
  out.ass === fs.readFileSync('workflow/classic-golden.ass', 'utf8'));
check('a clip with no style is classic', out.style === 'classic');
check('an unknown style falls back to classic',
  ['nope', 42, null, '__proto__', 'constructor', 'toString'].every((s) => {
    const r = run(1080, 1920, { words }, { style: s });
    return r.style === 'classic' && r.ass === out.ass;
  }));

const SRC = fs.readFileSync('workflow/ass-generator.js', 'utf8');
const presetsAt = SRC.indexOf('const PRESETS = {');
const presetBlock = SRC.slice(presetsAt, SRC.indexOf('\n};', presetsAt));
const STYLES = [...presetBlock.matchAll(/^  (\w+): \{/gm)].map((m) => m[1]);
check('ten styles to choose from', STYLES.length === 10, STYLES.join(','));

// The fonts the captions-api image installs (Dockerfile). A family libass
// cannot find is silently replaced by a fallback, so this is checked here.
const INSTALLED = ['Montserrat ExtraBold', 'Montserrat Black', 'Poppins SemiBold',
  'Bebas Neue', 'Bangers', 'Playfair Display SemiBold', 'Anton'];

const parseFull = (ass) => ass.split('\n').filter((l) => l.startsWith('Dialogue:')).map((line) => {
  const f = line.slice('Dialogue: '.length).split(',');
  const toSec = (t) => { const [h, m, s] = t.split(':'); return Number(h) * 3600 + Number(m) * 60 + Number(s); };
  return { layer: Number(f[0]), start: toSec(f[1]), end: toSec(f[2]), style: f[3], text: f.slice(9).join(',') };
});
const plain = (t) => t.replace(/\{[^}]*\}/g, '');
const styleLine = (ass, name) => (ass.match(new RegExp(`^Style: ${name},([^,]+),(\\d+),`, 'm')) || []);

for (const key of STYLES) {
  const r = run(1080, 1920, { words }, { style: key });
  const all = parseFull(r.ass);
  const ev = all.filter((e) => e.layer === 0);
  const [, font, size] = styleLine(r.ass, 'Reel');
  const bad = [];
  if (r.style !== key) bad.push(`reported ${r.style}`);
  if (!INSTALLED.includes(font)) bad.push(`font ${font} is not installed`);
  if (!ev.length) bad.push('no captions');
  if (r.caption_count !== ev.length) bad.push(`caption_count ${r.caption_count} vs ${ev.length}`);
  if (!ev.every((e) => e.start >= 0 && e.start < e.end)) bad.push('a line ends before it starts');
  if (!ev.every((e, i) => i === 0 || ev[i - 1].end <= e.start + 1e-6)) bad.push('lines overlap');
  const shown = plain(ev.map((e) => e.text).join(' ')).toUpperCase();
  const missing = SPEECH.filter(([w]) => !shown.includes(w.toUpperCase()));
  if (missing.length) bad.push(`missing ${missing.map(([w]) => w).join(',')}`);
  if (rerun1(r.words, key).ass !== r.ass) bad.push('re-render differs from the first pass');
  const [, , small] = styleLine(run(720, 1280, { words }, { style: key }).ass, 'Reel');
  if (Math.abs(Number(small) - Number(size) * 720 / 1080) > 1) bad.push(`size ${small} at 720 vs ${size} at 1080`);

  if (key === 'box') {
    const top = all.filter((e) => e.layer === 1);
    if (top.length !== ev.length) bad.push(`${top.length} box lines for ${ev.length} captions`);
    if (!top.every((e, i) => e.start === ev[i].start && e.end === ev[i].end && e.style === 'ReelBox'))
      bad.push('a box line is not aligned with its caption');
    if (!top.every((e) => (e.text.match(/\\alpha&H00&/g) || []).length === 1))
      bad.push('a box line does not light exactly one word');
  }
  if (key === 'karaoke') {
    for (const e of ev) {
      const kf = [...e.text.matchAll(/\\kf(\d+)/g)].map((m) => Number(m[1]));
      if (kf.length !== plain(e.text).trim().split(/\s+/).length) bad.push('a word without its sweep');
      if (kf.reduce((a, b) => a + b, 0) > Math.round((e.end - e.start) * 100) + 1) bad.push('sweep outlasts its line');
    }
  }
  if (key === 'reveal' && !ev.every((e) => (e.text.match(/\\t\(0,\d+,\\alpha&H00&\)/g) || []).length === 1))
    bad.push('a line does not bring in exactly one word');
  if (key === 'punch' && !ev.every((e) => plain(e.text).trim().split(/\s+/).length <= 2))
    bad.push('more than two words at once');
  if (['clean', 'subtitle'].includes(key) && ev.some((e) => /\\1c/.test(e.text)))
    bad.push('colours a word in a plain style');
  if (key === 'neon' && !ev.every((e) => /\\blur/.test(e.text))) bad.push('a line without the glow');
  if (key === 'comic') {
    const tilts = ev.map((e) => Number((e.text.match(/\\frz(-?[\d.]+)/) || [])[1]));
    if (!tilts.every(Number.isFinite) || !tilts.some((t) => t > 0) || !tilts.some((t) => t < 0))
      bad.push('tilt does not alternate');
  }
  check(`${key}: ${font} ${size}px, ${ev.length} captions`, bad.length === 0, bad.join('; '));
}

// A single word wider than the frame is scaled to fit; ordinary words are not.
const huge = run(1080, 1920, { words: [{ word: 'Anticonstitutionnellement', start: 0.1, end: 1.2 }] },
  { style: 'punch' });
check('a word too wide for the frame is scaled down to fit',
  /\\t\(0,\d+,\\fscx([1-9]\d?)\\fscy\1\)/.test(huge.ass));
check('ordinary words keep full size',
  parseFull(run(1080, 1920, { words }, { style: 'punch' }).ass)
    .every((e) => e.text.includes('\\fscx100\\fscy100)')));

console.log('\n--- sample output ---');
console.log(out.ass.split('\n').slice(0, 12).join('\n'));
console.log('...');
console.log(parseEvents(out.ass).slice(0, 6)
  .map((e) => `${e.start.toFixed(2)}-${e.end.toFixed(2)}  ${e.text.replace(/\{[^}]*\}/g, '|')}`)
  .join('\n'));

console.log(`\n${failures === 0 ? 'ALL CHECKS PASSED' : failures + ' CHECK(S) FAILED'}\n`);
process.exit(failures === 0 ? 0 : 1);
