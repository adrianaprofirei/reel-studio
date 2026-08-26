// ============================================================================
// Build ASS subtitles — this is the body of the "Build Captions" Code node.
//
// Edit the STYLE block below and re-import (or just paste into the node in the
// n8n editor) to change how captions look. Nothing else needs rebuilding: the
// captions-api container only shells out to ffmpeg, it has no opinion on style.
//
// Every measurement is a fraction of the real video dimensions, and the ASS
// header declares PlayResX/PlayResY as those same dimensions — so one set of
// numbers renders identically on a 1080x1920 reel and a 720x1280 one.
// ============================================================================

const STYLE = {
  fontFamily: 'Montserrat ExtraBold',  // verified against fc-list in the image

  // --- geometry, as fractions of the frame ---------------------------------
  fontSizePct:   0.084,   // 91px at 1080 wide
  marginVPct:    0.245,   // 470px up from the bottom at 1920 tall — the 3/4
                          // mark, which also clears the ~380px of Instagram and
                          // TikTok UI (handle, caption, music ticker, buttons)
  sideMarginPct: 0.093,   // 100px each side at 1080, so nothing kisses the edge
  outlinePct:    0.0056,  // 6px at 1080
  shadowPct:     0.0019,  // 2px at 1080

  // --- colour (ASS is &HAABBGGRR — alpha first, then BLUE GREEN RED) --------
  primary:      '&H00FFFFFF',  // white
  highlight:    '&H000AD6FF',  // amber #FFD60A — the word being spoken
  outlineColor: '&H00000000',  // black

  // --- rhythm ---------------------------------------------------------------
  uppercase:   true,
  maxWords:    3,     // words on screen at once
  maxChars:    16,    // ...unless they are long ones
  pauseBreak:  0.35,  // silence longer than this forces a new group
  bridgeGap:   0.60,  // gaps shorter than this are held rather than blanked,
                      // so captions do not flicker between phrases
  minGroupDur: 0.35,  // nothing flashes by faster than this
  tailPad:     0.12,  // hold a group slightly past its last word
  popMs:       90,    // scale-in when a new group appears
};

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

function groupWords(words) {
  const groups = [];
  let current = [];

  for (const word of words) {
    if (current.length) {
      const prev = current[current.length - 1];
      const gap = word.start - prev.end;
      const joined = current.map((w) => w.text).concat(word.text).join(' ');
      const endsSentence = /[.!?…]$/.test(prev.text);

      if (current.length >= STYLE.maxWords ||
          joined.length > STYLE.maxChars ||
          gap > STYLE.pauseBreak ||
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

    let end = last.end + STYLE.tailPad;
    if (next) {
      const gapToNext = next[0].start - last.end;
      // Hold through short gaps so the screen never blinks empty mid-sentence.
      end = gapToNext <= STYLE.bridgeGap ? next[0].start : Math.min(end, next[0].start);
    } else {
      end = Math.max(end, start + STYLE.minGroupDur);
    }
    // Never overlap the next group — two stacked captions read as a bug.
    end = Math.max(end, start + 0.12);
    if (next) end = Math.min(end, Math.max(next[0].start, start + 0.12));

    return { words, start, end };
  });
}

// --------------------------------------------------------------- ASS emission

function buildAss(words, width, height) {
  const fontSize   = Math.round(width * STYLE.fontSizePct);
  const marginV    = Math.round(height * STYLE.marginVPct);
  const sideMargin = Math.round(width * STYLE.sideMarginPct);
  const outline    = Math.max(1, Math.round(width * STYLE.outlinePct));
  const shadow     = Math.max(0, Math.round(width * STYLE.shadowPct));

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
    // Bold is 0 on purpose: the face is already ExtraBold, and asking libass to
    // embolden it again gives you a smeared synthetic weight.
    `Style: Reel,${STYLE.fontFamily},${fontSize},${STYLE.primary},${STYLE.highlight},` +
      `${STYLE.outlineColor},&H00000000,0,0,0,0,100,100,0,0,1,${outline},${shadow},2,` +
      `${sideMargin},${sideMargin},${marginV},1`,
    '',
    '[Events]',
    'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text',
  ];

  const events = [];
  for (const group of groupWords(words)) {
    const texts = group.words.map((w) =>
      escapeAss(STYLE.uppercase ? w.text.toUpperCase() : w.text));

    group.words.forEach((word, i) => {
      // One Dialogue line per active word. ASS karaoke (\k) fills text in
      // permanently as it goes; we want only the current word lit, so each
      // state gets its own line.
      const from = i === 0 ? group.start : Math.max(word.start, group.start);
      const nextWord = group.words[i + 1];
      const to = nextWord ? Math.min(nextWord.start, group.end) : group.end;
      if (to - from < 0.02) return;

      const body = texts
        .map((t, j) => (j === i
          ? `{\\1c${STYLE.highlight}}${t}{\\1c${STYLE.primary}}`
          : t))
        .join(' ');

      const pop = i === 0 && STYLE.popMs > 0
        ? `{\\fscx88\\fscy88\\t(0,${STYLE.popMs},\\fscx100\\fscy100)}`
        : '';

      events.push(`Dialogue: 0,${ts(from)},${ts(to)},Reel,,0,0,0,,${pop}${body}`);
    });
  }

  return { ass: header.concat(events).join('\n') + '\n', events: events.length };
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
// Both then run the same grouping and the same STYLE below, which is the whole
// point: correcting a misheard word must not change how the captions look, and
// editing STYLE must reach clips that have already been rendered once.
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
const { ass, events } = buildAss(words, width, height);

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
    // The exact array this render was built from — normalised, sorted, with the
    // segment fallback already applied. The sidecar stores it, and it is what
    // the caption editor loads. Without it a misheard word could only be fixed
    // by uploading the clip again.
    words,
    ass,
  },
}];
