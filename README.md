# Reel Studio

**Generate short vertical videos with Google's Veo and Gemini models, caption
them automatically, and collect the batch — from one web page.**

Drop a folder of clips on it and they come back with burned-in karaoke
subtitles. Or skip the footage entirely: pair a library of images with a
library of voice-over lines, hit Generate, and a few hundred finished,
captioned reels arrive without you touching the tab again.

<p align="center">
  <img src="docs/img/karaoke-demo.gif" width="270" alt="Karaoke captions: three words on screen, the spoken one lit amber">
</p>

<p align="center"><sub>
Montserrat ExtraBold, centred at the 3/4 mark, the word currently being spoken
in amber. This clip is <a href="docs/img/make-demo.sh">generated from the real
caption engine</a> against handwritten word timings — no footage from anywhere
is in this repository.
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

`captions-api` owns everything physical: the files, ffmpeg, the font, the
queue, the accounts, the Google calls. The n8n workflow owns the *thinking*:
which model transcribes, and what the captions look like. Seven nodes.

**Video never enters n8n.** Only a small mp3 and a few KB of subtitle text
cross that boundary. n8n persists binary data through its execution store, so
pushing 8 MB reels through it would write every clip into the database on the
way past, for no benefit at all. The split also means caption styling is edited in a browser — change a
number in a Code node, hit re-render, done — with no rebuild and no restart.

---

## What it does

**Captioning**
- Whisper (`whisper-1`, `verbose_json`, word-level timestamps) → karaoke ASS →
  ffmpeg/libass burn-in. Language auto-detected per clip.
- Geometry expressed as *fractions of the frame*, so a 720×1280 upload and a
  1080×1920 one render proportionally identically. Rotation metadata resolved
  at probe time.
- **Transcript editor.** Whisper mishears names and accents. Every render keeps
  the exact word array it was built from, so a misheard word is fixed in the
  page and re-burned — no second transcription, no cost. A word can be
  corrected, split in two or deleted; every other word keeps its timing.
- Re-rendering also picks up style changes, so an edit to the Code node reaches
  clips rendered yesterday.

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
- Cost is shown next to the button *before* the click, for the whole batch.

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

**Caption geometry is fractional and the ASS header declares the real frame
size.** One set of numbers, every resolution. The margin is 24.5% up from the
bottom, which is both the aesthetic 3/4 mark and clear of the ~380px of
Instagram/TikTok chrome — handle, caption, music ticker, button rail.

**The font is a static ExtraBold TTF, never the variable one.** libass renders
a variable font at its default instance, so a variable Montserrat silently
gives you Regular weight and nothing errors.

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
list is an edit and a restart, and the same file drives both the picker cards
and the estimate shown before spending.

---

## Stack

| | |
|---|---|
| API | Python 3.12, FastAPI, uvicorn, one worker |
| Storage | SQLite in WAL mode, one file. No ORM |
| Media | ffmpeg 7.1.5 + libass, `-threads 1`, `nice -n 10` |
| Front end | **Vanilla JS and CSS. No framework, no bundler, no build step** — two `<script>` tags |
| Orchestration | n8n (7-node workflow, imported as JSON) |
| Transcription | OpenAI `whisper-1` |
| Generation | Google Vertex AI — Veo 3.x, Gemini Omni Flash, Gemini image models |
| Deploy | Docker Compose, nginx reverse proxy, one container |
| Secrets | AES-GCM (`cryptography`), scrypt passwords, hashed session tokens |

~12,500 lines: 5,600 Python, 4,700 front end, the rest workflow and tests.
The only runtime dependencies are eight pinned pip packages and ffmpeg.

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
| Concurrency | 1 render, 1 zip, 4 generations per user, 2 image calls per user |
| Container | capped at 900 MB and 1.0 CPU, so a runaway ffmpeg is the container's problem and not the host's |

Generation cost is the dominant term by three orders of magnitude — roughly
$0.40 per 8-second clip on Veo 3.1 Lite against $0.001 to caption it. That
asymmetry is why the estimate is rendered next to the button and why the
catalogue is data.

---

## Tests

No CI, because the media path needs ffmpeg, a live server and real network.
Every suite is runnable and every one passes:

```bash
# 36 checks on caption timing, grouping, ASS escaping, geometry and fallbacks
docker run --rm -v "$PWD:/w" -w /w --entrypoint node \
  docker.n8n.io/n8nio/n8n:2.31.7 workflow/test-ass.js

# 111 checks on templates, pairing, batch statuses, paging, endpoint resolution
docker run --rm -v "$PWD:/w" -w /w --entrypoint python \
  captions-api:latest /w/test-units.py

# the scheduler: old FIFO against round-robin on real workloads, no Vertex calls
docker run --rm -v "$PWD:/w" -w /w -e DATA_DIR=/tmp/s --entrypoint python \
  captions-api:latest /w/test-scheduler.py

# 17 checks driving the shipped scheduler against a temporary database
docker run --rm -v "$PWD:/w" -w /w -e DATA_DIR=/tmp/l --entrypoint python \
  captions-api:latest /w/test-scheduler-live.py

./test-access.sh    # 85 checks — 72 attempts to reach another account's data, all refused
./test-batch.sh     # 35 checks on the batch pipeline against a live server, spends nothing
./test-e2e.sh       # upload → transcribe → burn → download, writes real frames
```

Two of those are worth a sentence. `test-access.sh` creates its own admin and
its own member, then makes 72 attempts to read the other's workspaces, jobs,
library, zips, templates and batches — including as an admin, and including
with the service token — asserts every one is refused, checks the 9 things each
account *should* be able to do still work, and deletes both accounts on the way
out. It needs no password of yours. `test-batch.sh` links a *deliberately broken* Google credential to a
throwaway account, so it drives template → pairing → queue → workers → failure
bookkeeping → retry → sweeper without a single billable call reaching Vertex.

The re-render path is asserted rather than trusted: re-rendering an *unedited*
transcript must reproduce the ASS byte for byte. If that check ever fails,
re-rendering has quietly become a second implementation of the caption
generator.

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
  prompts.py            the prompt template and its {{Voice-over}} substitution
  library.py            images and voice-overs — statuses, filters, counters
  media.py              the only module that shells out to ffmpeg
  secretbox.py          AES-GCM for stored Google credentials
  manage.py             CLI administration, for the first account
  models.json           the model catalogue: ids, prices, options, which surface
  static/               the whole front end. No build step

workflow/
  ass-generator.js      ← ALL caption styling lives here
  test-ass.js           36 checks on timing, grouping, escaping, geometry
  build-workflow.py     embeds the generator verbatim into the workflow JSON
  reel-captions.json    import this into n8n

fonts/                  Montserrat ExtraBold, static TTF (OFL)
docs/                   everything below, plus the demo and how it is rebuilt
Dockerfile              python:3.12-slim + ffmpeg + the font, asserted at build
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
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | The two processes, four queues, state machines and schema |
| [DEPLOYMENT.md](docs/DEPLOYMENT.md) | Install from a bare box, and every way it fails |
| [GOOGLE-CLOUD.md](docs/GOOGLE-CLOUD.md) | Linking an account, ADC vs service account, the two Vertex surfaces, cost |
| [CAPTIONS.md](docs/CAPTIONS.md) | The style block, the geometry, the editor |
| [SECURITY.md](docs/SECURITY.md) | Auth model, workspace isolation, crypto, the hostile-webhook rules |
| [API.md](docs/API.md) | All 78 endpoints |
| [SCALING.md](docs/SCALING.md) | What breaks first, and what to change to add models, languages, workers or a second box |

---

## Status

Honest about what has and has not been exercised:

- **Verified end to end** — upload, probe, transcribe, ASS build, burn, poster,
  download, zip; the transcript editor (a word corrected, one split in two, one
  deleted, all three burned into the frames, with no second Whisper call);
  workspace isolation; the batch pipeline's bookkeeping, retry and resume.
- **In daily production use** — over 17,000 generated clips finished since
  August 2026, in 176 batches and up to 1,164 in a single day, by three people
  working at the same time; endpoint and region resolution for every model in
  the catalogue.
- **Not yet exercised** — two of the four Omni Flash durations (4 s and 6 s);
  8 s and 10 s carry all of the volume. The API accepts durations as free-form
  strings and the model only rejects a bad one at generation time.

---

## Licence

MIT — see [LICENSE](LICENSE). Montserrat is included under the SIL Open Font
Licence 1.1; see [fonts/OFL.txt](fonts/OFL.txt).
