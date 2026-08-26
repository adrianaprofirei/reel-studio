// Drives the real Build Captions generator (workflow/ass-generator.js) outside
// n8n, exactly the way workflow/test-ass.js does, and writes the ASS the demo
// clip is burned from.
//
// No footage, no microphone and no OpenAI call is involved: the word timings
// below are handwritten, which is the whole point — what the README shows is
// the styling engine, not anybody's video.
//
// Driven by make-demo.sh; run that, not this.

const fs = require('fs');

// [word, start, end] — what a Whisper `verbose_json` response would have
// returned for a ~7.5 second read, written by hand.
const SPEECH = [
  ['Everything', 0.15, 0.78], ['you', 0.78, 0.92], ['see', 0.92, 1.20],
  ['here', 1.20, 1.52], ['was', 1.60, 1.80], ['generated', 1.80, 2.45],
  ['and', 2.45, 2.62], ['captioned', 2.62, 3.25], ['automatically.', 3.25, 4.10],
  ['One', 4.55, 4.85], ['prompt', 4.85, 5.30], ['in,', 5.30, 5.62],
  ['a', 5.90, 6.00], ['finished', 6.00, 6.55], ['reel', 6.55, 6.90], ['out.', 6.90, 7.30],
];

const src = fs.readFileSync('/w/workflow/ass-generator.js', 'utf8');
const job = { job_id: 'a1b2c3d4e5f60718', filename: 'demo.mp4', width: 1080, height: 1920 };

// The two n8n globals the Code node reads, stubbed the way the test suite
// stubs them.
const $ = () => ({ first: () => ({ json: { body: job } }) });
const $input = {
  first: () => ({
    json: { words: SPEECH.map(([word, start, end]) => ({ word, start, end })) },
  }),
};

const out = new Function('$', '$input', src)($, $input)[0].json;
fs.writeFileSync('/out/caption-frame.ass', out.ass);
console.log(`${out.word_count} words -> ${out.caption_count} caption events`);
