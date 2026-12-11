# Reel Studio

**Generate short vertical videos with Google's Veo and Gemini models, caption
them automatically in ten styles, and cut long podcast-style reels out of many
clips — from one web page.**

Drop a folder of clips on it and they come back with burned-in karaoke
subtitles. Pair a library of images with a library of voice-over lines, hit
Generate, and a few hundred finished, captioned reels arrive without you
touching the tab again. Or paste a ninety-second script: one photo becomes one
speaker, every line becomes a clip, and the clips come back as a single reel,
cut without the dead air between them and captioned.

<p align="center">
  <img src="docs/img/karaoke-demo.gif" width="270" alt="Karaoke captions: three words on screen, the spoken one lit amber">
</p>

<p align="center"><sub>
The classic style: Montserrat ExtraBold, centred at the 3/4 mark, the word
currently being spoken in amber. This clip is <a href="docs/img/make-demo.sh">generated
from the real caption engine</a> against handwritten word timings — no footage
from anywhere is in this repository.
</sub></p>

<table>
<tr>
<td align="center"><img src="app/static/styles/classic.jpg" width="128" alt="Classic: bold caps, the spoken word in amber"><br><sub>Classic</sub></td>
<td align="center"><img src="app/static/styles/box.jpg" width="128" alt="Highlight box: the spoken word on a violet box"><br><sub>Highlight box</sub></td>
<td align="center"><img src="app/static/styles/punch.jpg" width="128" alt="One word: one big word at a time"><br><sub>One word</sub></td>
<td align="center"><img src="app/static/styles/karaoke.jpg" width="128" alt="Karaoke: words fill with green as they are said"><br><sub>Karaoke</sub></td>
<td align="center"><img src="app/static/styles/clean.jpg" width="128" alt="Clean: calm sentence case with a soft shadow"><br><sub>Clean</sub></td>
</tr>
<tr>
<td align="center"><img src="app/static/styles/subtitle.jpg" width="128" alt="Subtitle bar: white on a dark bar"><br><sub>Subtitle bar</sub></td>
<td align="center"><img src="app/static/styles/neon.jpg" width="128" alt="Neon: tall glowing letters, the spoken word in pink"><br><sub>Neon</sub></td>
<td align="center"><img src="app/static/styles/comic.jpg" width="128" alt="Comic: yellow comic lettering"><br><sub>Comic</sub></td>
<td align="center"><img src="app/static/styles/serif.jpg" width="128" alt="Elegant: italic serif, the spoken word in gold"><br><sub>Elegant</sub></td>
<td align="center"><img src="app/static/styles/reveal.jpg" width="128" alt="Build-up: words appear one by one"><br><sub>Build-up</sub></td>
</tr>
</table>

<p align="center"><sub>
The ten caption styles, exactly as the app's picker shows them: each preview is
rendered by the same generator and libass, over a drawn backdrop
(<a href="workflow/build-previews.sh">build-previews.sh</a>).
</sub></p>

---

## What it actually is

Two processes, split along a deliberate line.

```
   browser                    captions-api  (FastAPI + ffmpeg)         n8n
      │                              │                                  │
      │── POST /api/jobs  ──────────►│                                  │
      │   (mp4s, hundreds)           │── probe, extract ~80 KB mp3      │
      │                              │── webhook ──────────────────────►│
      │                              │                                  │── GET /audio
      │                              │◄─────────────────────────────────│   (mp3 only)
      │                              │                                  │── whisper-1
      │                              │                                  │   word timings
      │                              │◄──── POST /burn  (ASS text) ─────│── build ASS
      │                              │      202 immediately             │
      │                              │── ffmpeg burn-in, 1 at a time    │
      │── GET /download.zip ────────►│                                  │
      │   ZIP64, store-only          │                                  │
```

`captions-api` owns everything physical: the files, ffmpeg, the fonts, the
queues, the accounts, the Google calls. The n8n workflow owns the *thinking*:
which model transcribes, and what the captions look like. Seven nodes.

**Video never enters n8n.** Only a small mp3 and a few KB of subtitle text
cross that boundary. n8n persists binary data through its execution store, so
pushing 8 MB reels through it would write every clip into the database on the
way past, for no benefit at all. The split also means caption styling is
edited in a browser — change a number in a Code node, hit re-render, done —
with no rebuild and no restart.

### A long reel goes through that path twice

```
 script ─► lines ─► one clip per line, one photo, through the ordinary generation queue
                                      │
 each clip brought to 720×1280, 24 fps and the same loudness, then joined ─► raw cut
                                      │
 raw cut ─► n8n + Whisper ─► words              (/burn intercepted: nothing is burned)
                                      │
 editor: rules (free) or Gemini (watches the cut) ─► ranges to keep, checked
                                      │
 each range cut frame-exact with PCM audio, joined by stream copy, one AAC encode
                                      │
 words moved onto the new timeline ─► n8n again, Whisper skipped ─► burned in its style
```

The result is an ordinary clip: its transcript can be corrected, its style
changed, and it downloads like any other. **Combine selected** in Clips runs
the same pipeline on clips that already exist.

---

## What it does

**Captioning**
- Whisper (`whisper-1`, `verbose_json`, word-level timestamps) → ASS →
  ffmpeg/libass burn-in. Language auto-detected per clip.
- **Ten styles** — Classic, Highlight box, One word, Karaoke, Clean, Subtitle
  bar, Neon, Comic, Elegant and Build-up — with a default per workspace and a
  picker that plays each one. Restyling a hundred finished clips is free: they
  are burned again from their stored words, with no second transcription.
- Geometry expressed as *fractions of the frame*, so a 720×1280 upload and a
  1080×1920 one render proportionally identically. Rotation metadata resolved
  at probe time.
- **Transcript editor.** Whisper mishears names and accents. Every render keeps
  the exact word array it was built from, so a misheard word is fixed in the
  page and re-burned — no second transcription, no cost. A word can be
  corrected, split in two or deleted; every other word keeps its timing.

**Long reels**
- Paste a script, pick one photo and a model. The script is cut into
  clip-sized lines at sentence ends, every line becomes a clip of the same
  speaker, and once the last one lands the reel is cut and captioned on its
  own — a minute and a half of podcast-style talking head from a dozen
  8–10 s clips.
- **Two editors on one engine.** *Rules* (free) trims every clip to its words
  and shortens long pauses. *Gemini* watches the raw cut and also drops the
  takes where the voice changes, a sentence is cut off, a line repeats or the
  language slips — a few cents a reel, billed to the user's own Google project.
  **Re-cut** makes a second version from the same clips with the other editor,
  so the two can be compared side by side.
- An optional alternating zoom at every cut hides the jump.
- **A refused clip gets a new line, not a retry.** Its line can be rewritten
  and only that clip is made again; the rest of the reel is kept.

**Generation**
- **Veo 3 / 3.1 / Fast / Lite** through `predictLongRunning`, and **Gemini
  Omni Flash** through the Interactions API at `global`. One scheduler and one
  poller drive both; only the collect step branches. Output goes to the user's
  own Cloud Storage bucket, or comes back inline when they have not linked one.
- **Fair between people.** Work is held per user and handed out round-robin; a
  user at their concurrency cap is skipped, never waited on, so one person's
  200-clip batch does not make a colleague's ten clips wait behind it.
- **Image generation and editing** (Gemini "Nano Banana" family) whose output
  lands straight in the Library as an ordinary asset — edit forty photos with
  one instruction, then pair them with voice-overs as if you had uploaded them.
- **Per-user Google credentials.** Everyone links their own GCP project and
  bills to it. Either an ADC login file or a service account key; both are
  sealed with AES-GCM, bound to the user id, and never returned by the API.
- Every model card carries its list price, so the cost of a choice is visible
  before the click.

**Batches**
- Pair the *n*th image with the *n*th voice-over, render one prompt template per
  pair, queue the lot. 500 pairs per click.
- Runs entirely server-side: close the tab, lose the connection, restart the
  container — the queue is the database table, and a boot sweep re-queues
  anything in flight.
- A failure never stops the queue. The pair is marked `failed`, the reason is
  written onto both the image and the line, and the next pair starts.

**The rest of a real product**
- Email + password accounts, one-owner workspaces, an admin panel, a command
  palette, keyboard shortcuts, live counters and ETAs, paging, filtering,
  search, thumbnails for every clip, shift-click range selection, and
  a single-file ZIP64 download of an entire batch.
- An interface redesigned in December 2026 around one design system: what you
  are making comes first and the live feed sits underneath it; AA contrast,
  visible focus, status never shown by colour alone, previews that play only
  on hover, and reduced motion respected. A headless browser drives and
  photographs every screen at desktop and phone size.

---

## The decisions worth reading

Most of this repository is ordinary. These parts are not, and each exists
because the obvious version was tried first.

**`/burn` returns 202 and renders from its own queue.** If the n8n node waited
for ffmpeg instead, the 300th execution in a batch would hold a connection open
for the better part of an hour and time out. The queue is a single-consumer
`asyncio.Queue`, so uploading 300 clips queues 300 renders — it does not start
300 encoders on a 2-core box.

**The generation queue is round-robin per user, and nothing sleeps in it.** The
first version was one FIFO with a single submitter that paused for three seconds
whenever the user at its head was at their cap — and everybody's work paused
with it. On a real two-person day of 455 generations only 4.79 of 8 slots were
busy on average while work was waiting. Holding work per user, skipping a full
user instead of waiting on them, and running the Vertex call as its own task
takes that day from 122 to 76 minutes in simulation, and a colleague's 10 clips
queued behind a 200-clip batch from a 15.9-minute wait to 1.1.

**The zip is built to a temp file, not streamed.** Streaming a zip means data
descriptors, because entry sizes are not known when the local headers go out,
and Windows Explorer handles those badly — silently extracting the first
handful of entries. A seekable file puts the real size and CRC in every local
header, so every extractor reads it and the browser gets a real progress bar.
The cost is disk, not RAM: pages are dropped from the cache as they are
written, which took one 540 MB zip from walking the container to its 900 MB cap
down to a 44 MB steady state.

**A long reel is cut from what was said, not from what was written.** The
script says what should be heard; Whisper says what was heard, and when. Every
generated clip carries dead air at both ends, so the free editor keeps each one
from 0.12 s before its first word to 0.20 s after its last, shortens any
silence longer than 0.55 s to about a quarter of a second, and never cuts inside
a word.

**Gemini edits, but never has the last word.** The AI editor watches a small
proxy of the raw cut, sound included, next to the lines that were meant to be
said, the word timings and the free editor's draft, and answers through a JSON
schema: what to keep, and what it noticed. None of it is trusted. Ranges are
clamped to the reel, overlaps merged, any edge that lands inside a word moved
out so the whole word stays — and anything unusable falls back to the free cut,
with a note on the reel saying why.

**Every piece frame-exact, PCM in between, one AAC encode at the end.** AAC
works in 1024-sample frames with encoder priming, so joining dozens of AAC
pieces nudges the sound against the picture at every join. Each kept range is
rendered as its own short piece with uncompressed audio, the pieces are joined
by stream copy, and only the final pass encodes AAC. Piece by piece, rather than
one filtergraph that splits the input, also keeps memory flat inside a 900 MB
container. `test-longreel-media.py` holds the line: beeps and white flashes
planted at known moments must still coincide — and sit where the remapped words
say — after the cut, the join and the encode.

**The second pass skips Whisper.** After the cut the words are moved onto the
new timeline and sent back through the path the transcript editor uses, so the
reel is captioned without a second transcription, and its words can be
corrected and re-burned like any clip's.

**A refused line is rewritten, not retried.** Veo's filters refuse some
sentences every time — "prominent individuals" for a line that names nobody —
and a retry sends the same words. Each refused clip is listed on the reel with
its line and the model's reason; the rewritten line replaces the old one inside
that clip's own prompt, and only that clip is made again, so a dozen finished
clips are not thrown away over one.

**Styles are data, and the original look is pinned.** The ten styles are one
base plus each preset's changes, inside the same generator, so n8n applies them
and a change of style is a free re-render from stored words. The classic preset
must reproduce the pre-styles output byte for byte against a golden file — the
guard that adding nine looks moved no existing caption.

**Caption geometry is fractional and the ASS header declares the real frame
size.** One set of numbers, every resolution. The margin is 24.5% up from the
bottom, which is both the aesthetic 3/4 mark and clear of the ~380px of
Instagram/TikTok chrome — handle, caption, music ticker, button rail.

**Fonts are static TTFs, checked by name, and measured the way libass measures
them.** libass renders a variable font at its default instance, so a variable
Montserrat silently gives you Regular weight and nothing errors — every face
here is a static TTF. libass also substitutes a family it cannot find, just as
silently, so the image build lists all seven by their exact family names and
fails if fontconfig is missing one. And libass sizes a face so that its Windows
ascent plus descent equal the font size, not its em: the line-fitting that
keeps a long word on screen uses each font's widths per *that* unit, with wide
letters weighted above narrow ones, or a word in Anton or Bebas Neue would run
off the edge.

**The webhook is treated as hostile.** It is publicly reachable, so every
sidecar URL the workflow calls is built from a hardcoded host plus a job id,
never from the webhook body — a caller-supplied URL would be an SSRF primitive
that also hands over the service token. The sidecar independently rejects any
job id that is not 16 hex characters.

**The service token cannot read anything.** `CAPTIONS_TOKEN` drives exactly
three n8n callbacks. Every browser route needs a session instead, so the token
sitting in an n8n credential cannot list, download or zip a single clip.

**Google's own discovery document was wrong, and the error lied.** The
published `v1beta1` discovery advertises `interactions:create` with a nested
protobuf envelope. Every field name in it validates, and it answers
`400 RESOURCE_PROJECT_INVALID` for every model in every region — which reads
exactly like "your project is not allowlisted for this preview" and is not. The
working endpoint is the flat one the Gemini API documents. That cost a day and
a support request that was never needed; the whole finding is written up in
[docs/GOOGLE-CLOUD.md](docs/GOOGLE-CLOUD.md#do-not-trust-the-discovery-document).

**Two Google surfaces, one picker.** Veo is regional and 404s at `global`;
Omni Flash is `global`-only and 404s at `us-central1`. `global` is also not a
region prefix — the host is the bare `aiplatform.googleapis.com`, and getting
that wrong produces a 404 that reads exactly like a wrong model id. Which
surface a model uses is a column in a JSON catalogue, not a branch in the code.

**A 429 from Vertex means "too fast", not "no".** Default per-project image
quota is small enough that a batch of seventeen exhausts it in under five
seconds, so retryable statuses back off — 8s, 16s, 32s, 64s, 120s — instead of
turning an ordinary rate limit into fifteen dead pictures.

**Prices live in `app/models.json`, not in code.** Correcting Google's price
list is an edit and a restart, and the same file prints the price on every
model card.

---

## Stack

| | |
|---|---|
| API | Python 3.12, FastAPI, uvicorn, one worker |
| Storage | SQLite in WAL mode, one file. No ORM |
| Media | ffmpeg 7.1.6 + libass, `-threads 1`, `nice -n 10` |
| Front end | **Vanilla JS and CSS. No framework, no bundler, no build step** — two `<script>` tags |
| Orchestration | n8n (7-node workflow, imported as JSON) |
| Transcription | OpenAI `whisper-1` |
| Generation | Google Vertex AI — Veo 3.x, Gemini Omni Flash, Gemini image models |
| AI editing | `gemini-3-flash-preview` on Vertex AI at `global`, answering through a JSON schema |
| Fonts | Seven static OFL faces, each checked by name when the image is built |
| Deploy | Docker Compose, nginx reverse proxy, one container |
| Secrets | AES-GCM (`cryptography`), scrypt passwords, hashed session tokens |

~19,000 lines: 7,700 Python, 6,700 front end, 1,100 workflow and 3,600 of
tests. The only runtime dependencies are eight pinned pip packages and ffmpeg.

---

## Quick start

Needs Docker, an existing n8n instance on the same Docker network, and an
OpenAI key in an n8n credential.

```bash
git clone https://github.com/<you>/reel-studio.git && cd reel-studio

cp .env.example .env
# set CAPTIONS_TOKEN, PUBLIC_BASE, and
#   CAPTIONS_SECRET_KEY=$(python3 -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())")

docker compose up -d                 # builds the image, starts captions-api
sudo ./apply-nginx.sh                # adds the /captions/ location, validates, rolls back on failure
./create-credential.sh               # puts CAPTIONS_TOKEN into an n8n header-auth credential

docker cp workflow/reel-captions.json n8n:/tmp/w.json
docker exec n8n n8n import:workflow --input=/tmp/w.json
# then ACTIVATE the workflow in n8n — import leaves it inactive

./manage.sh create-admin you@example.com 'a-good-password' 'Your Name'
```

Open `$PUBLIC_BASE/`, sign in, name a workspace, drop clips on it.

Full walkthrough, including the nginx `client_max_body_size` that otherwise
413s every single upload: **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**.

---

## Measured

On one 2 vCPU / 3.7 GiB VPS, which is also running the n8n instance:

| | |
|---|---|
| Burn-in | ~9s per 720×1280 clip, ~14s at 1080×1920 — roughly 1.5× realtime |
| n8n execution | 3.8s average, 11s worst — flat regardless of queue depth |
| A 300-clip batch | 45–70 minutes of rendering, ~$0.30 of Whisper, ~2.4 GB of disk |
| A long reel's AI edit | 2.6¢ on average and 4.7¢ at most, over the first four reels Gemini cut |
| Concurrency | 1 encode at a time (renders and long-reel assembly share one lock), 1 zip, 4 generations per user, 2 image calls per user |
| Container | capped at 900 MB and 1.0 CPU, so a runaway ffmpeg is the container's problem and not the host's |

Generation cost is the dominant term by three orders of magnitude — roughly
$0.40 per 8-second clip on Veo 3.1 Lite against $0.001 to caption it. That
asymmetry is why every model card carries its price and why the catalogue is
data.

---

## Tests

No CI, because the media path needs ffmpeg, a live server and real network.
Every suite is runnable, every one passes, and the command for each is in its
first lines.

| Suite | What it proves | Spends |
|---|---|---|
| `workflow/test-ass.js` | 52 checks: caption timing, grouping, ASS escaping, geometry at two resolutions, fallbacks, and every style — classic byte-identical to its golden file | nothing |
| `test-units.py` | 171 checks: templates, pairing, batch statuses, paging, endpoint resolution, long reels and the style catalogue | nothing |
| `test-scheduler.py` | the old FIFO against round-robin on real workloads | nothing |
| `test-scheduler-live.py` | 17 checks driving the shipped scheduler against a temporary database | nothing |
| `test-longreel-media.py` | the long-reel renderer on synthetic clips: beeps and flashes stay together, where the remapped words say, through cut, join and encode | nothing, no network |
| `test-longreel-pipeline.py` | long reels end to end against a private copy of the app, beside a stand-in for the n8n workflow that "hears" beeps as words | nothing, no network |
| `ui-check/run.sh` | every screen driven and photographed by a headless browser at desktop and phone size, against a seeded private copy | nothing, no network |
| `test-access.sh` | nearly a hundred checks that one account cannot reach another's data | nothing |
| `test-batch.sh` | 35 checks on the batch pipeline against a live server | nothing |
| `test-e2e.sh` | upload → transcribe → burn → download, writes real frames | about a cent of Whisper |
| `test-longreel-live.sh` | a long reel through nginx, the real workflow and real Whisper, from a speech synthesiser's voice | about a cent of Whisper |

Two of those are worth a sentence. `test-access.sh` creates its own admin and
its own member, then tries to read the other's workspaces, jobs, library, zips,
templates, batches and long reels — including as an admin, and including with
the service token — asserts every attempt is refused, checks that what each
account *should* be able to do still works, and deletes both accounts on the
way out. It needs no password of yours. `test-batch.sh` links a *deliberately
broken* Google credential to a throwaway account, so it drives template →
pairing → queue → workers → failure bookkeeping → retry → sweeper without a
single billable call reaching Vertex.

The re-render path is asserted rather than trusted: re-rendering an *unedited*
transcript must reproduce the ASS byte for byte, in every style. If that check
ever fails, re-rendering has quietly become a second implementation of the
caption generator.

---

## Repository layout

```
app/                    the service — FastAPI, one container
  main.py               routes, the render queue, the zip builder, retention
  db.py                 schema, migration, and the one access rule
  auth.py               passwords, sessions, the two kinds of caller
  gcloud.py             everything that knows Google exists: both Vertex surfaces
  generate.py           the video queue — round-robin scheduler, poller, sweeper, resume
  images.py             the image queue — one worker, backoff on 429
  batches.py            pairing, batch creation, progress
  longreel.py           long reels — splitting, the free editor, cut checks, word remapping, assembly
  editor_ai.py          the Gemini editor — prompt, schema, proxy, cost
  caption_styles.py     the style catalogue the picker shows
  prompts.py            the prompt template and its {{Voice-over}} substitution
  library.py            images and voice-overs — statuses, filters, counters
  media.py              the only module that shells out to ffmpeg
  secretbox.py          AES-GCM for stored Google credentials
  manage.py             CLI administration, for the first account
  models.json           the model catalogue: ids, prices, options, which surface
  static/               the whole front end. No build step
    styles/             the picker's previews, rendered by workflow/build-previews.sh

workflow/
  ass-generator.js      ← ALL caption styling lives here: the base and the ten presets
  test-ass.js           52 checks, every style included
  classic-golden.ass    the original look, byte for byte
  build-workflow.py     embeds the generator verbatim into the workflow JSON
  reel-captions.json    import this into n8n
  build-previews.sh     draws the picker's previews with the real generator
  preview-ass.js        their sample line · preview-bg.jpg, their drawn backdrop

fonts/                  seven static TTFs (OFL), credited in fonts/README.md
ui-check/               the headless-browser check of every screen
docs/                   everything below, plus the demo and how it is rebuilt
Dockerfile              python:3.12-slim + ffmpeg + the fonts, each asserted at build
docker-compose.yml      cpu and memory caps live here
nginx-captions.conf     the location blocks · apply-nginx.sh applies them safely
manage.sh               ./manage.sh create-admin …
backup.sh               nightly snapshot of the database and the key that seals it
retry-failed-captions.py  re-captions clips whose captions step failed, no regeneration
test-*.sh, test-*.py    the suites
```

The service is called `captions-api` throughout: the project began as a
captioning sidecar and grew a generation pipeline around it. The container
name, the compose service and the image kept the original name rather than
being renamed under a running deployment.

---

## Documentation

| | |
|---|---|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | The two processes, the queues, state machines and schema |
| [DEPLOYMENT.md](docs/DEPLOYMENT.md) | Install from a bare box, and every way it fails |
| [GOOGLE-CLOUD.md](docs/GOOGLE-CLOUD.md) | Linking an account, ADC vs service account, the two Vertex surfaces, cost |
| [CAPTIONS.md](docs/CAPTIONS.md) | The ten styles, the geometry, the editor |
| [SECURITY.md](docs/SECURITY.md) | Auth model, workspace isolation, crypto, the hostile-webhook rules |
| [API.md](docs/API.md) | All 91 endpoints |
| [SCALING.md](docs/SCALING.md) | What breaks first, and what to change to add models, languages, workers or a second box |

---

## Status

Honest about what has and has not been exercised:

- **Verified end to end** — upload, probe, transcribe, ASS build, burn, poster,
  download, zip; the transcript editor (a word corrected, one split in two, one
  deleted, all three burned into the frames, with no second Whisper call);
  workspace isolation; the batch pipeline's bookkeeping, retry and resume; long
  reels from a script and from existing clips, with both editors; rewriting a
  refused line in a real reel.
- **In daily production use** — over 21,000 generated clips finished since
  August 2026, in 220 batches and up to 1,164 in a single day, by three people
  working at the same time; endpoint and region resolution for every model in
  the catalogue. Long reels since December: five so far, 8 clips and 57 s on
  average and up to 13 clips and 94 s, four of them cut by Gemini.
- **Live, but not yet chosen for a real clip** — the nine new caption styles,
  since 10 December 2026. They pass the generator suite at two resolutions and
  their previews are real libass renders, but every production clip so far is
  still in the classic look.
- **Not yet exercised** — two of the four Omni Flash durations (4 s and 6 s);
  8 s and 10 s carry all of the volume. The API accepts durations as free-form
  strings and the model only rejects a bad one at generation time.

---

## Licence

MIT — see [LICENSE](LICENSE). The seven caption faces in `fonts/` — Montserrat,
Poppins, Bebas Neue, Bangers, Playfair Display and Anton — are under the SIL
Open Font Licence 1.1; see [fonts/OFL.txt](fonts/OFL.txt) and the credits in
[fonts/README.md](fonts/README.md).
