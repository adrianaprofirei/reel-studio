// Writes one .ass per caption style for the picker's previews, using the real
// generator on one spoken line. build-previews.sh runs it; see there.
//   node workflow/preview-ass.js <out-dir>
const fs = require('fs');

const SRC = fs.readFileSync('workflow/ass-generator.js', 'utf8');
const at = SRC.indexOf('const PRESETS = {');
const STYLES = [...SRC.slice(at, SRC.indexOf('\n};', at)).matchAll(/^  (\w+): \{/gm)].map((m) => m[1]);

// French, as most clips here are, and it shows the accents and apostrophes.
const LINE = [
  ['Honnêtement,', 0.10, 0.70], ['trouver', 0.75, 1.05], ['quelqu’un', 1.10, 1.50],
  ['aujourd’hui,', 1.55, 2.10], ['c’est', 2.30, 2.50], ['presque', 2.55, 2.90],
  ['plus', 2.95, 3.15], ['dur', 3.20, 3.45], ['qu’avant.', 3.50, 4.10],
];
const words = LINE.map(([word, start, end]) => ({ word, start, end }));

// The poster is the frame at this second: where each style shows its look
// best (One word shows its amber beat there).
const POSTER = { punch: 1.25 };

const out = process.argv[2];
for (const style of STYLES) {
  const body = { job_id: 'preview', filename: 'preview.mp4', width: 720, height: 1280, style };
  const $ = () => ({ first: () => ({ json: { body } }) });
  const $input = { first: () => ({ json: { words, language: 'french' } }) };
  const r = new Function('$', '$input', SRC)($, $input)[0].json;
  if (r.style !== style) throw new Error(`${style} fell back to ${r.style}`);
  fs.writeFileSync(`${out}/${style}.ass`, r.ass);
  fs.writeFileSync(`${out}/${style}.at`, String(POSTER[style] ?? 3.05));
}
console.log(`${STYLES.length} styles: ${STYLES.join(' ')}`);
