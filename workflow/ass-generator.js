// ============================================================================
// Build ASS subtitles — this is the body of the "Build Captions" Code node.
//
// Every caption style lives in PRESETS below. The sidecar sends the one a clip
// should get as `style` in the webhook body. Anything it does not recognise,
// or no style at all (every clip made before styles existed), renders as
// `classic`, exactly as it always did.
//
// Edit a preset here and re-import (or paste this file into the node in the
// n8n editor): the next clip picks it up, and "Re-render" brings an old clip
// back in the new look. The captions-api container only shells out to ffmpeg;
// the one thing it must have is every font named below (see its Dockerfile).
//
// Every measurement is a fraction of the real video dimensions, and the ASS
// header declares PlayResX/PlayResY as those same dimensions — so one set of
// numbers renders identically on a 1080x1920 reel and a 720x1280 one.
// ============================================================================

// Classic: the look every clip had before there was a choice, and still the
// default. Each preset in PRESETS lists only what it changes from this.
const BASE = {
  fontFamily: 'Montserrat ExtraBold',  // verified against fc-list in the image
  italic: false,

  // --- geometry, as fractions of the frame ---------------------------------
  fontSizePct:   0.084,   // 91px at 1080 wide
  marginVPct:    0.245,   // 470px up from the bottom at 1920 tall — the 3/4
                          // mark, which also clears the ~380px of Instagram and
                          // TikTok UI (handle, caption, music ticker, buttons)
  sideMarginPct: 0.093,   // 100px each side at 1080, so nothing kisses the edge
  outlinePct:    0.0056,  // 6px at 1080
  shadowPct:     0.0019,  // 2px at 1080
  spacingPct:    0,       // extra letter spacing
  blurPct:       0,       // softens the outline into a halo or a glow
  borderStyle:   1,       // 1 = outline and shadow, 3 = a box behind each line

  // --- colour (ASS is &HAABBGGRR — alpha first, then BLUE GREEN RED) --------
  primary:      '&H00FFFFFF',  // white
  highlight:    '&H000AD6FF',  // amber #FFD60A — the word being spoken
  outlineColor: '&H00000000',  // black
  backColor:    '&H00000000',  // the shadow

  // --- rhythm ---------------------------------------------------------------
  uppercase:   true,
  maxWords:    3,     // words on screen at once
  maxChars:    16,    // ...unless they are long ones
  pauseBreak:  0.35,  // silence longer than this forces a new group
  bridgeGap:   0.60,  // gaps shorter than this are held rather than blanked,
                      // so captions do not flicker between phrases
  minGroupDur: 0.35,  // nothing flashes by faster than this
  tailPad:     0.12,  // hold a group slightly past its last word
  popMs:       90,    // scale-in when a new group appears...
  popFrom:     88,    // ...from this percentage of full size
  fadeMs:      0,     // or a fade-in instead

  // --- how the spoken word is shown ----------------------------------------
  //   word     the group stays put and the spoken word changes colour
  //   group    the group appears whole; nothing marks the spoken word
  //   box      the spoken word sits on a solid box
  //   karaoke  words fill with colour as they are said, and stay filled
  //   reveal   words appear one by one as they are said
  mode: 'word',

  // Average letter width as a fraction of the font size, measured from the
  // font with fontTools (libass sizes a face so that its usWinAscent +
  // usWinDescent equal the font size, so this is not the same as per-em), plus
  // ~7% for safety. Only used to catch a single word too wide for the frame,
  // which is then scaled down to fit instead of running off both edges.
  charW: 0.51,
};

const PRESETS = {
  classic: {},

  // Same face and rhythm as classic; the spoken word sits on a violet box.
  box: {
    mode: 'box',
    highlight: '&H00FFFFFF',     // the text on the box
    boxColor:  '&H00ED3A7C',     // violet #7C3AED
    boxPadPct: 0.011,            // 12px of box around the word at 1080
  },

  // One big word at a time, slammed in. Very short words ride with the next.
  punch: {
    fontFamily: 'Montserrat Black',
    fontSizePct: 0.15, marginVPct: 0.33, sideMarginPct: 0.06,
    outlinePct: 0.0085, shadowPct: 0.003,
    mode: 'group', maxWords: 1, joinShort: 3, maxChars: 12,
    popMs: 120, popFrom: 125,
    cycle: ['&H00FFFFFF', '&H00FFFFFF', '&H000AD6FF'],  // every third in amber
    charW: 0.52,
  },

  // Words fill with green as they are spoken, and stay green.
  karaoke: {
    fontSizePct: 0.08, mode: 'karaoke', maxWords: 4, maxChars: 22,
    highlight: '&H0066E02E',     // the fill, green #2EE066
  },

  // Sentence case, no colour games, a soft shadow. Calm, for talking heads.
  clean: {
    fontFamily: 'Poppins SemiBold',
    fontSizePct: 0.068, marginVPct: 0.22,
    outlinePct: 0.0026, shadowPct: 0, blurPct: 0.005,
    outlineColor: '&H50000000',
    uppercase: false, mode: 'group', maxWords: 7, maxChars: 32,
    popMs: 0, fadeMs: 110, charW: 0.36,
  },

  // White on a dark bar, like film subtitles.
  subtitle: {
    fontFamily: 'Poppins SemiBold',
    fontSizePct: 0.056, marginVPct: 0.2,
    outlinePct: 0.012, shadowPct: 0,
    borderStyle: 3, outlineColor: '&H38000000',   // the bar, 78% opaque
    uppercase: false, mode: 'group', maxWords: 9, maxChars: 38,
    popMs: 0, charW: 0.36,
  },

  // Tall glowing letters; the spoken word glows pink.
  neon: {
    fontFamily: 'Bebas Neue',
    fontSizePct: 0.13, outlinePct: 0.005, shadowPct: 0,
    spacingPct: 0.0025, blurPct: 0.011,
    primary:   '&H00FFF8E6', outlineColor:     '&H00FFD200',  // ice / cyan
    highlight: '&H00F0D6FF', highlightOutline: '&H00A22BFF',  // blush / pink
    maxChars: 18, popMs: 0, fadeMs: 80, charW: 0.32,
  },

  // Yellow comic lettering that bounces in, tilting one way then the other.
  comic: {
    fontFamily: 'Bangers',
    fontSizePct: 0.135, outlinePct: 0.008, shadowPct: 0.006, spacingPct: 0.002,
    primary: '&H0000E6FF', highlight: '&H00FFFFFF',   // yellow, spoken in white
    maxChars: 16, popMs: 140, popFrom: 70, bounce: 112, tilt: 3,
    charW: 0.26,
  },

  // Italic serif in sentence case; the spoken word in soft gold.
  serif: {
    fontFamily: 'Playfair Display SemiBold', italic: true,
    fontSizePct: 0.078, marginVPct: 0.24,
    outlinePct: 0.0016, shadowPct: 0, blurPct: 0.003,
    outlineColor: '&H80000000', highlight: '&H008AD0F5',
    uppercase: false, maxWords: 6, maxChars: 28,
    popMs: 0, fadeMs: 120, charW: 0.38,
  },

  // Condensed caps that build up word by word as they are spoken.
  reveal: {
    fontFamily: 'Anton',
    fontSizePct: 0.105, outlinePct: 0.006, shadowPct: 0.0025, spacingPct: 0.001,
    mode: 'reveal', maxWords: 5, maxChars: 20, popMs: 0, revealMs: 90,
    charW: 0.30,
  },
};

function pickStyle(key) {
  const name = typeof key === 'string' && Object.prototype.hasOwnProperty.call(PRESETS, key)
    ? key : 'classic';
  return { name, S: Object.assign({}, BASE, PRESETS[name]) };
}

// ---------------------------------------------------------------- formatting

function ts(seconds) {
  // ASS wants H:MM:SS.cc — centiseconds, single-digit hour, no padding on it.
  let cs = Math.max(0, Math.round(seconds * 100));
  const h = Math.floor(cs / 360000); cs -= h * 360000;
  const m = Math.floor(cs / 6000);   cs -= m * 6000;
  const s = Math.floor(cs / 100);    cs -= s * 100;
  const p2 = (n) => String(n).padStart(2, '0');
  return `${h}:${p2(m)}:${p2(s)}.${p2(cs)}`;
}

function num(x) {
  // Whole numbers print as they always did ("0", "6"); fractions get one decimal.
  const r = Math.round(x * 10) / 10;
  return Number.isInteger(r) ? String(r) : r.toFixed(1);
}

function escapeAss(text) {
  // Braces open override blocks and backslashes start tags, so literal ones in
  // the transcript have to be neutralised before they reach libass.
  return String(text)
    .replace(/\\/g, '\\\\')
    .replace(/\{/g, '\\{')
    .replace(/\}/g, '\\}')
    .replace(/\r?\n/g, ' ')
    .trim();
}

// ------------------------------------------------------------ word extraction

function normalizeWords(words) {
  const out = [];
  for (const w of words || []) {
    const text = String(w.word ?? w.text ?? '').trim();
    if (!text) continue;
    const start = Number(w.start);
    const end = Number(w.end);
    if (!Number.isFinite(start) || !Number.isFinite(end)) continue;
    out.push({ text, start: Math.max(0, start), end: Math.max(end, start + 0.05) });
  }
  return out.sort((a, b) => a.start - b.start);
}

function wordsFromSegments(segments) {
  // Fallback when the API returns no word array. Spread each segment's duration
  // across its words by character length — an approximation, but it keeps the
  // 2-3 word rhythm instead of dumping whole sentences on screen.
  const out = [];
  for (const seg of segments || []) {
    const start = Number(seg.start);
    const end = Number(seg.end);
    const parts = String(seg.text || '').trim().split(/\s+/).filter(Boolean);
    if (!parts.length || !Number.isFinite(start) || !Number.isFinite(end)) continue;

    const total = parts.reduce((n, p) => n + p.length, 0) || 1;
    const span = Math.max(0.1, end - start);
    let cursor = start;
    for (const part of parts) {
      const dur = (part.length / total) * span;
      out.push({ text: part, start: cursor, end: cursor + dur });
      cursor += dur;
    }
  }
  return out;
}

// -------------------------------------------------------------------- grouping

function groupWords(words, S) {
  const groups = [];
  let current = [];

  for (const word of words) {
    if (current.length) {
      const prev = current[current.length - 1];
      const gap = word.start - prev.end;
      const joined = current.map((w) => w.text).concat(word.text).join(' ');
      const endsSentence = /[.!?…]$/.test(prev.text);
      // "à", "le", "on": a word this short rides with the next one rather than
      // flashing up on its own (one-word styles only).
      const limit = S.joinShort && current.length === 1 && current[0].text.length <= S.joinShort
        ? S.maxWords + 1 : S.maxWords;

      if (current.length >= limit ||
          joined.length > S.maxChars ||
          gap > S.pauseBreak ||
          endsSentence) {
        groups.push(current);
        current = [];
      }
    }
    current.push(word);
  }
  if (current.length) groups.push(current);

  return groups.map((words, i) => {
    const next = groups[i + 1];
    const last = words[words.length - 1];
    const start = words[0].start;

    let end = last.end + S.tailPad;
    if (next) {
      const gapToNext = next[0].start - last.end;
      // Hold through short gaps so the screen never blinks empty mid-sentence.
      end = gapToNext <= S.bridgeGap ? next[0].start : Math.min(end, next[0].start);
    } else {
      end = Math.max(end, start + S.minGroupDur);
    }
    // Never overlap the next group — two stacked captions read as a bug.
    end = Math.max(end, start + 0.12);
    if (next) end = Math.min(end, Math.max(next[0].start, start + 0.12));

    return { words, start, end };
  });
}

// --------------------------------------------------------------- ASS emission

function buildAss(words, width, height, S) {
  const fontSize   = Math.round(width * S.fontSizePct);
  const marginV    = Math.round(height * S.marginVPct);
  const sideMargin = Math.round(width * S.sideMarginPct);
  const outline    = Math.max(1, Math.round(width * S.outlinePct));
  const shadow     = Math.max(0, Math.round(width * S.shadowPct));
  const spacing    = width * S.spacingPct;
  const blur       = width * S.blurPct;

  const style = (name, primary, secondary, outlineColor, borderStyle, border, drop) =>
    `Style: ${name},${S.fontFamily},${fontSize},${primary},${secondary},` +
    `${outlineColor},${S.backColor},0,${S.italic ? -1 : 0},0,0,100,100,${num(spacing)},0,` +
    `${borderStyle},${border},${drop},2,${sideMargin},${sideMargin},${marginV},1`;

  // Karaoke fills from SecondaryColour to PrimaryColour, so there the fill
  // colour has to be the primary one.
  const styles = S.mode === 'karaoke'
    ? [style('Reel', S.highlight, S.primary, S.outlineColor, S.borderStyle, outline, shadow)]
    : [style('Reel', S.primary, S.highlight, S.outlineColor, S.borderStyle, outline, shadow)];
  if (S.mode === 'box') {
    // A second, transparent copy of each line on top. Only the spoken word is
    // made visible in it, and with BorderStyle 3 libass draws a box behind
    // each visible letter, so the box lands exactly on that word.
    const pad = Math.max(1, Math.round(width * S.boxPadPct));
    styles.push(style('ReelBox', S.highlight, S.highlight, S.boxColor, 3, pad, 0));
  }

  const header = [
    '[Script Info]',
    'ScriptType: v4.00+',
    `PlayResX: ${width}`,
    `PlayResY: ${height}`,
    'WrapStyle: 0',
    'ScaledBorderAndShadow: yes',
    'YCbCr Matrix: TV.709',
    '',
    '[V4+ Styles]',
    'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, ' +
      'BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, ' +
      'BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding',
    // Bold is 0 on purpose: every face here is already the weight we want, and
    // asking libass to embolden it again gives you a smeared synthetic weight.
    ...styles,
    '',
    '[Events]',
    'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text',
  ];

  // A single word wider than the frame cannot wrap, so it would run off both
  // edges. Estimate its width from the font's average letter and scale the
  // whole group down just enough. Ordinary words never trigger this.
  // Letters far from the average are weighted, so a word full of Ms and Ws or
  // of Is and Ls is not misjudged by much.
  const room = width - 2 * sideMargin - 2 * outline;
  const letters = (t) => Array.from(t).reduce((n, ch) =>
    n + (/[MWŒÆmwœæ]/.test(ch) ? 1.5 : /[IÎÍÌÏiîíìïlj.,;:!'’]/.test(ch) ? 0.45 : 1), 0);
  const fit = (texts) => {
    const wide = Math.max(...texts.map((t) =>
      letters(t) * S.charW * fontSize + Math.max(0, Array.from(t).length - 1) * spacing));
    return wide > room ? Math.max(0.5, Math.floor((room / wide) * 100) / 100) : 1;
  };

  const lead = (first, scale, k) => {
    const tags = [];
    const full = Math.round(scale * 100);
    if (first && S.popMs > 0) {
      const from = Math.round(scale * S.popFrom);
      if (S.bounce) {
        const over = Math.round(scale * S.bounce);
        const mid = Math.round(S.popMs / 2);
        tags.push(`\\fscx${from}\\fscy${from}\\t(0,${mid},\\fscx${over}\\fscy${over})` +
                  `\\t(${mid},${S.popMs},\\fscx${full}\\fscy${full})`);
      } else {
        tags.push(`\\fscx${from}\\fscy${from}\\t(0,${S.popMs},\\fscx${full}\\fscy${full})`);
      }
    } else if (full < 100) {
      tags.push(`\\fscx${full}\\fscy${full}`);
    }
    if (first && S.fadeMs > 0) tags.push(`\\fad(${S.fadeMs},0)`);
    if (blur > 0) tags.push(`\\blur${num(blur)}`);
    if (S.tilt) tags.push(`\\frz${num(k % 2 ? -S.tilt * 0.7 : S.tilt)}`);
    return tags.length ? `{${tags.join('')}}` : '';
  };

  const events = [];
  let captions = 0;
  const line = (layer, from, to, name, text) => {
    events.push(`Dialogue: ${layer},${ts(from)},${ts(to)},${name},,0,0,0,,${text}`);
    if (layer === 0) captions++;
  };

  groupWords(words, S).forEach((group, k) => {
    const texts = group.words.map((w) =>
      escapeAss(S.uppercase ? w.text.toUpperCase() : w.text));
    const scale = fit(texts);

    if (S.mode === 'group' || S.mode === 'karaoke') {
      let body = texts.join(' ');
      if (S.mode === 'karaoke') {
        // \kf sweeps each word over the time until the next one starts.
        body = group.words.map((w, i) => {
          const next = group.words[i + 1];
          const until = next ? next.start : w.end;
          const cs = Math.max(1, Math.round((until - Math.max(w.start, group.start)) * 100));
          return `{\\kf${cs}}${texts[i]}`;
        }).join(' ');
      }
      const tint = S.cycle && S.cycle[k % S.cycle.length] !== S.primary
        ? `{\\1c${S.cycle[k % S.cycle.length]}}` : '';
      line(0, group.start, group.end, 'Reel', lead(true, scale, k) + tint + body);
      return;
    }

    group.words.forEach((word, i) => {
      // One Dialogue line per active word. ASS karaoke (\k) fills text in
      // permanently as it goes; here only the current word is marked, so each
      // state gets its own line.
      const from = i === 0 ? group.start : Math.max(word.start, group.start);
      const nextWord = group.words[i + 1];
      const to = nextWord ? Math.min(nextWord.start, group.end) : group.end;
      if (to - from < 0.02) return;
      const pre = lead(i === 0, scale, k);

      if (S.mode === 'box') {
        line(0, from, to, 'Reel', pre + texts.join(' '));
        const lit = texts.map((t, j) => (j === i ? `{\\alpha&H00&}${t}{\\alpha&HFF&}` : t));
        line(1, from, to, 'ReelBox', `${pre}{\\alpha&HFF&}${lit.join(' ')}`);
      } else if (S.mode === 'reveal') {
        // Words still to come are drawn fully transparent, so the line is laid
        // out once and nothing shifts as it fills in.
        const body = texts.map((t, j) => {
          if (j < i) return t;
          if (j === i) return `{\\alpha&HFF&\\t(0,${S.revealMs},\\alpha&H00&)}${t}`;
          return j === i + 1 ? `{\\alpha&HFF&}${t}` : t;
        }).join(' ');
        line(0, from, to, 'Reel', pre + body);
      } else {
        const on = `{\\1c${S.highlight}${S.highlightOutline ? `\\3c${S.highlightOutline}` : ''}}`;
        const off = `{\\1c${S.primary}${S.highlightOutline ? `\\3c${S.outlineColor}` : ''}}`;
        const body = texts.map((t, j) => (j === i ? `${on}${t}${off}` : t)).join(' ');
        line(0, from, to, 'Reel', pre + body);
      }
    });
  });

  return { ass: header.concat(events).join('\n') + '\n', events: captions };
}

// ------------------------------------------------------------------ n8n glue

const job = $('Webhook').first().json.body;

// Two ways in, and they meet here on purpose.
//
//   first pass — the webhook body has no words, so the clip went through Fetch
//                Audio and Transcribe, and $input is Whisper's response.
//   re-render  — the sidecar posted hand-edited words in the webhook body, the
//                "Re-render?" node routed straight here, and no audio was
//                fetched and no OpenAI call was made.
//
// Both then run the same grouping and the same preset, which is the whole
// point: correcting a misheard word must not change how the captions look, and
// editing a preset must reach clips that have already been rendered once.
const rerender = Array.isArray(job.words) && job.words.length > 0;
const transcript = rerender ? job : $input.first().json;

let words = normalizeWords(transcript.words);
if (!words.length) words = normalizeWords(wordsFromSegments(transcript.segments));
if (!words.length) {
  throw new Error(rerender
    ? 'the edited transcript has no usable words left'
    : 'Whisper returned no usable words — the clip may be silent or music-only');
}

const width = Number(job.width) || 1080;
const height = Number(job.height) || 1920;
const { name: style, S } = pickStyle(job.style);
const { ass, events } = buildAss(words, width, height, S);

// Only the job id travels onward. The nodes that call the sidecar build their
// URLs from a hardcoded host, so nothing the webhook caller sent can redirect
// them somewhere else.
return [{
  json: {
    job_id: job.job_id,
    filename: job.filename,
    language: transcript.language || null,
    caption_count: events,
    word_count: words.length,
    // The preset actually used, after the fallback: what the sidecar records.
    style,
    // The exact array this render was built from — normalised, sorted, with the
    // segment fallback already applied. The sidecar stores it, and it is what
    // the caption editor loads. Without it a misheard word could only be fixed
    // by uploading the clip again.
    words,
    ass,
  },
}];
