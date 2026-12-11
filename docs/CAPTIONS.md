# Captions

Everything about how captions look lives in **one place**: the `BASE` and
`PRESETS` blocks at the top of `workflow/ass-generator.js`, which is the body of the `Build
Captions` Code node. Edit it in the n8n editor and the next clip picks it up —
no rebuild, no restart, no deploy.

<p align="center">
  <img src="img/caption-frame.png" width="270" alt="A rendered frame: ONE PROMPT IN, with PROMPT lit amber">
</p>

---

## Ten styles

| Key | Name | Look | Font |
|---|---|---|---|
| `classic` | Classic | Bold caps, the spoken word in amber | Montserrat ExtraBold |
| `box` | Highlight box | The spoken word on a violet box | Montserrat ExtraBold |
| `punch` | One word | One big word at a time, slammed in | Montserrat Black |
| `karaoke` | Karaoke | Words fill with green as they are said | Montserrat ExtraBold |
| `clean` | Clean | Calm sentence case with a soft shadow | Poppins SemiBold |
| `subtitle` | Subtitle bar | White on a dark bar, like film subtitles | Poppins SemiBold |
| `neon` | Neon | Tall glowing letters, the spoken word in pink | Bebas Neue |
| `comic` | Comic | Yellow comic lettering that bounces in | Bangers |
| `serif` | Elegant | Italic serif, the spoken word in gold | Playfair Display SemiBold Italic |
| `reveal` | Build-up | Words appear one by one as they are said | Anton |

`BASE` holds the classic values below, and each preset lists only what it
changes. The app sends a style key with every job: a workspace has a default,
and selected clips can be restyled in one go. An unknown key falls back to
classic, and so do `__proto__` and its friends, because presets are looked up
with `hasOwnProperty`. The workflow's output names the style it actually used.

What libass makes possible here: the box is a second layer drawn with
`BorderStyle 3`; karaoke uses `\kf`, which fills each word from
`SecondaryColour` to `PrimaryColour` while it is said; the neon glow is `\blur`,
which with an outline blurs only the outline.

**Fitting the line.** libass scales a face so that its Windows ascent plus
descent equal the font size, not its em. Each preset therefore carries its
font's character width per *font-size* unit, and words are measured letter by
letter (an M is wider than an i), so a group that would run off the frame is
scaled down rather than cut.

To add a style: add the preset, add its key, name and blurb to
`app/caption_styles.py`, put a new font in `fonts/` and in the Dockerfile's
check, run `workflow/build-previews.sh`, and run both suites. `test-units.py`
checks that the app's keys and the generator's presets agree and that every
preview exists.

## The classic values

`BASE` is the classic style, and every preset starts from it.

| Setting | Value | Why |
|---|---|---|
| `fontFamily` | Montserrat ExtraBold | A **static** TTF, not Google's variable font — libass renders a variable font at its default instance, which silently gives you Regular weight and errors nowhere |
| `fontSizePct` | 0.084 → **91px** at 1080 wide | Large enough to read at arm's length, short enough to keep three words on one line |
| `marginVPct` | 0.245 → **470px** up at 1920 tall | The 3/4 mark. It also clears the ~380px of Instagram/TikTok chrome — handle, caption, music ticker, button rail |
| `sideMarginPct` | 0.093 → 100px each side | So nothing kisses the edge |
| `outlinePct` / `shadowPct` | 6px + 2px at 1080 | Survives any background without needing a box behind the text |
| `primary` | `&H00FFFFFF` white | |
| `highlight` | `&H000AD6FF` — `#FFD60A` amber | The word currently being spoken |
| `maxWords` / `maxChars` | 3 / 16 | An 8–10s clip is only ~25 words; small punches keep the eye still |
| `uppercase` | true | Convention, and more legible at phone size |
| `pauseBreak` | 0.35s | Silence longer than this forces a new group |
| `bridgeGap` | 0.60s | Gaps shorter than this are *held* rather than blanked, so captions do not flicker between phrases |
| `minGroupDur` | 0.35s | Nothing flashes past faster than this |
| `popMs` | 90 | Scale-in when a new group appears |

**ASS colours are `&HAABBGGRR`** — alpha, then **blue, green, red**. Not RGB.
Getting that backwards is the single most common edit mistake here.

## Geometry is fractional, deliberately

Every measurement above is a fraction of the real frame, and the ASS header
declares `PlayResX` / `PlayResY` as the video's **actual** dimensions. So one
set of numbers renders proportionally identically on a 1080×1920 reel and a
720×1280 one — there is no per-resolution branch anywhere.

Rotation metadata is resolved at probe time, before any of this runs, so a
portrait clip shot sideways still gets its captions in the right place rather
than off the edge of the frame.

## Common tweaks

Change `BASE` to move every style at once, or one preset to move only that look.

| Want | Change |
|---|---|
| Bigger / smaller text | `fontSizePct` |
| Higher / lower on screen | `marginVPct` — bigger is higher |
| A different highlight colour | `highlight`, remembering BGR |
| No highlight, plain white blocks | Set `highlight` equal to `primary` |
| More words per screen | `maxWords` **and** `maxChars` together |
| Sentence case | `uppercase: false` |
| No pop-in | `popMs: 0` |

A change here reaches clips that are **already rendered**: open one and hit
**Re-render**, and it comes back in the new style. Nothing is transcribed
again, so restyling a back catalogue costs render time and no API calls.

## After editing

```bash
docker run --rm -v "$PWD:/w" -w /w --entrypoint node \
  docker.n8n.io/n8nio/n8n:2.31.7 workflow/test-ass.js    # 52 checks
python3 workflow/build-workflow.py                       # re-embeds it in the JSON
workflow/build-previews.sh                               # a preset changed: redraw the previews
docker cp workflow/reel-captions.json n8n:/tmp/w.json
docker exec n8n n8n import:workflow --input=/tmp/w.json
# re-activate: import deactivates the workflow
```

`build-workflow.py` embeds `ass-generator.js` **verbatim** into the Code node,
so what runs in n8n is exactly the file the test suite exercised. There is no
second copy to drift.

The 52 checks cover timing (no overlaps, no flashes, no negative durations),
grouping against the word and character limits, pause and bridge behaviour, ASS
escaping of braces and backslashes, geometry at two resolutions, the uppercase
and highlight transforms, and the fallbacks — segments-only responses, empty
transcripts, missing dimensions. Every style is checked the same way, plus its
own tricks (karaoke's `\\kf` timing, the box layer, the neon blur), and classic
must match `classic-golden.ass`, written by the generator before styles existed,
byte for byte.

---

## Transcription

OpenAI **`whisper-1`**, `response_format=verbose_json`,
`timestamp_granularities[]=word`.

That exact combination is the point: it is what returns a per-word array with
`start` and `end`. The newer transcription models do not, and **without word
timings there is no karaoke highlight** — only a block of text appearing and
disappearing.

Language is auto-detected per clip. To pin it — noticeably more accurate on
short, noisy or music-heavy audio — add a `language` form field (`fr`, `it`,
`es`, `en`) to the `Transcribe` node.

Cost is about **$0.001 per 10-second clip**. A hundred reels is roughly ten
cents, which is why it is not the number anyone optimises.

If a clip has no speech, the workflow fails cleanly with a readable reason
rather than leaving the job hanging.

---

## When Whisper mishears

It will. Names, accents and music under the voice are where it slips, and
re-uploading does not help — the same audio mishears the same way.

So **the word array behind every render is kept**, and `✎` on any finished clip
opens it. Fixing a word and re-rendering costs one render and **no OpenAI call
at all**.

```
browser ──POST /recaption {words}──► captions-api ──webhook──► n8n
                                                                │
                                     "Re-render?" sees words, so Fetch Audio
                                     and Transcribe are never entered
                                                                │
        ◄────────── POST /burn ◄──────────────────── Build Captions
```

### The editor

The transcript *is* the interface: one box per word, in spoken order, with the
clip playing beside them and the current word lit as it goes.

| Want | Do |
|---|---|
| Fix a word | Click it and type. Every other word keeps its timing |
| Hear it again | Click any word — the video jumps to it |
| Add a word | Type it into its neighbour with a space. The two share that word's slot, split by length |
| Delete a word | The ✕ on the box, or empty it |
| Start over | **Reset** |

Then **Re-render**: `queued → rendering → ready`, with a new thumbnail, and its
"✓ got it" mark cleared — what you downloaded is no longer what the server has,
so the row stops claiming you have it. Edited clips carry an `edited` mark in
the list.

### What it deliberately does not do

**Timings.** Whisper's word timings are what put the highlight on the right
syllable, and nothing here lets you drag one. Fixing text is the common case by
a wide margin; re-timing by hand is not, and a UI for it would be the largest
thing on the page for the rarest job.

**Style.** Corrected words go back through the same `Build Captions` node that
made them the first time, so grouping, rhythm and every pixel of the styling
still come from exactly one place. The test suite asserts it: **re-rendering an
unedited transcript must reproduce the ASS byte for byte.** If that check ever
fails, re-rendering has quietly become a second implementation of the
generator.

### When it is not offered

The ✎ appears only when the words were kept and the clip is not busy.
Otherwise the reason shown is the server's own:

| | |
|---|---|
| Captioned before transcripts were stored | Nothing to show; re-uploading is the only route |
| Still working | Wait for it to land |
| Older than `RETENTION_HOURS` | The source mp4 is gone, so there is nothing to burn onto |

`POST /api/jobs/{id}/recaption` is deliberately more permissive than the
button: it needs a *source*, not a stored transcript, so a script can caption an
old clip by supplying words of its own.

---

## The demo in this repository

`docs/img/karaoke-demo.gif` and `caption-frame.png` are produced by
[`docs/img/make-demo.sh`](img/make-demo.sh), which drives the real generator
against handwritten word timings and burns the result with the real ffmpeg,
libass and font from the app image. Rerun it after a style change and the
documentation updates itself.

No footage from anywhere appears in this repository, and no OpenAI call is made
to build it.
