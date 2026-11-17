# Architecture

Two processes, one SQLite file, four background tasks and seven n8n nodes.
Everything else is detail.

---

## The split, and why it is where it is

```
┌──────────────────────────────────────────┐        ┌─────────────────────────┐
│  captions-api                            │        │  n8n                    │
│  FastAPI · uvicorn · one worker          │        │  Reel Captions workflow │
│                                          │        │  7 nodes                │
│  owns:  files, ffmpeg, the font,         │◄──────►│                         │
│         SQLite, accounts, sessions,      │ webhook│  owns:  which model     │
│         Google credentials, the queues   │ + 3    │         transcribes,    │
│                                          │ HTTP   │         and what the    │
│  hard things that must not be re-run     │ calls  │         captions look   │
│  on a whim                               │        │         like            │
└──────────────────────────────────────────┘        └─────────────────────────┘
```

The line is drawn so that **the things you want to change often live where
changing them is cheap**, and the things you never want to change by accident
live behind a container rebuild.

Caption styling is the thing that changes often. It is a `STYLE` object at the
top of a Code node, editable in a browser, and the next clip picks it up. No
rebuild, no restart, no deploy.

File handling, the render queue, authentication and anybody's Google
credentials are the things you do not want changed in a browser at 2am. They
are Python in a container.

**Video never crosses the boundary.** n8n persists binary data through its
execution store, so a reel travelling through it would be written to the
database on the way past. What crosses instead is an ~80 KB mp3 in one
direction and a few KB of ASS text in the other. The reel itself never leaves
`data/`.

### The seven nodes

```
Webhook ──► Re-render? ──true──────────────────────────► Build Captions ──► Burn Subtitles
              │                                              ▲
             false                                           │
              └──► Fetch Audio ──► Transcribe ───────────────┘
                        │              │                  │             │
                        └──────────────┴──────────────────┴─────────────┴──► Report Failure
```

| Node | Type | Does |
|---|---|---|
| `Webhook` | webhook | POST, header auth. The only entry point |
| `Re-render?` | if | Did the body carry hand-edited words? Then skip transcription entirely |
| `Fetch Audio` | httpRequest | `GET /api/jobs/{id}/audio` — the extracted mp3 |
| `Transcribe` | httpRequest | OpenAI `whisper-1`, `verbose_json`, `timestamp_granularities[]=word` |
| `Build Captions` | code | Grouping, timing and ASS generation. **The only place styling exists** |
| `Burn Subtitles` | httpRequest | `POST /api/jobs/{id}/burn` — returns 202 immediately |
| `Report Failure` | httpRequest | `POST /api/jobs/{id}/fail` — every node's error output lands here |

Every one of those URLs is built from a **hardcoded host constant plus the job
id**, never from the webhook body. See [SECURITY.md](SECURITY.md).

`whisper-1` specifically, and not the newer transcription models: it is the
combination that returns a per-word array with `start` and `end`. Without word
timings there is no karaoke highlight, and the newer models do not return them.

---

## The four queues

All four are `asyncio` primitives inside the one uvicorn worker, and all four
have the same shape: *the database is the queue of record, the in-memory queue
is only a nudge.* Anything the memory queue loses is picked back up by a sweep,
which is what makes a restart mid-batch a non-event.

| Queue | Concurrency | Why that number |
|---|---|---|
| **Render** (`RENDER_QUEUE`) | **1**, single consumer | ffmpeg on 2 cores. Uploading 300 clips queues 300 renders; it does not start 300 encoders |
| **Zip** (`ZIP_LOCK`) | **1**, a lock | A 155-clip zip is ~540 MB of temp file. Two at once, or one impatient double-click, would be 1 GB |
| **Video generation** | **4 per user** (`VEO_CONCURRENCY`), round-robin between users | Runs on Google's hardware, so it is not this box being protected — it is the user's per-project Veo quota. A user at the cap is skipped, never waited on |
| **Image generation** | **2 per user** (`IMAGE_CONCURRENCY`) | Same reason. Default image quota is small enough that a batch of seventeen exhausts it in seconds |

Plus a purge loop, hourly, that deletes jobs older than `RETENTION_HOURS`.

Seven long-lived tasks are started in the FastAPI lifespan: the render worker,
the purge loop, the generation submitter, the generation poller, the generation
sweeper, and the image worker and its sweeper — plus a one-off pass at boot
that gives a thumbnail to any clip on disk that lacks one. Each is wrapped so that an
exception logs and continues — **a worker that dies takes the feature with it
until the next restart**, which is the one failure mode with no user-visible
error message.

---

## Lifecycles

### A clip that was uploaded

```
uploading ─► preparing ─► queued ─► transcribing ─► queued_render ─► rendering ─► done
                                                                              └─► failed
```

1. `POST /api/jobs` accepts the multipart upload, writes it to `data/in/`,
   returns immediately with `accepted[]` and `rejected[]`. Nothing is blocking.
2. `_prepare` probes it with ffprobe — width, height, duration, rotation,
   audio codec — and extracts a mono 64 kbps mp3 to `data/work/`.
   **Rotation is resolved here**, so a portrait clip shot sideways gets its
   captions in the right place rather than off the edge.
3. It POSTs the webhook with the job id and three callback URLs, and stops.
4. n8n fetches the mp3, transcribes it, builds the ASS, and POSTs it to `/burn`.
5. `/burn` writes the ASS to `data/work/{id}.ass`, stores the word array on the
   row, pushes the id onto the render queue and answers **202**. This is the
   single most load-bearing decision in the pipeline: it means an n8n execution
   is ~3.8s regardless of how many clips are queued behind it, instead of
   holding a connection open for the length of an encode.
6. The render worker burns, generates a poster frame from the *output* (so the
   thumbnail shows the actual captions), records `render_seconds` and
   `out_bytes`, deletes the mp3, and sets `done`.

A generated clip with captions turned off skips all of this and goes straight
to `done`. Its thumbnail is taken from the clip itself, one at a time, so a
batch landing four clips at once does not compete with a render for the CPU.

### A clip whose captions were corrected

```
done ─► queued ─► rendering ─► done          (transcribing is never entered)
```

`POST /api/jobs/{id}/recaption` takes the corrected word array, sends it in the
webhook body, and `Re-render?` routes straight to `Build Captions`. No audio is
fetched and no OpenAI call is made.

The proof that this is genuinely a second path through the *same* generator and
not a reimplementation is asserted in the test suite: re-rendering an unedited
transcript must reproduce the ASS byte for byte.

The happy side effect is that re-rendering picks up `STYLE` edits, so changing
the font size in the Code node and hitting **Re-render** restyles yesterday's
clip without transcribing it again.

### A generated clip

```
queued ─► submitting ─► generating ─► downloading ─► done
                                                └─► failed
```

`done` here means the clip has been handed to the captions pipeline, where it
picks up a `jobs` row of its own and runs the upload lifecycle above.

Two long-running Google surfaces, driven by one submitter and one poller —
only the collect step branches:

| | `api: "veo"` | `api: "gemini"` |
|---|---|---|
| Submit | `{model}:predictLongRunning` | `v1beta1/…/interactions` |
| Poll | `fetchPredictOperation` | `GET …/interactions/{id}` |
| Output | written to **the user's own bucket** | same, via `gcs_uri` in `response_format` |
| Region | the credential's | `global`, on the bare host |

### Sharing it between people

Generation work is held **per user** and handed out **round-robin**. A user
already at `VEO_CONCURRENCY` is skipped, not waited on, and the Vertex call
runs as its own task, so a slow submission never stops the scheduler. The
poller collects up to `VEO_COLLECT_CONCURRENCY` (default 4) finished operations
at once, because collecting downloads the video, and one 20 MB download used to
hold up everybody else's poll.

The first version was a single FIFO whose one submitter slept for three seconds
whenever the user at its head was at the cap — and everyone's work slept with
it. On a real two-person day of 455 generations, only 4.79 of 8 slots were busy
on average while work was waiting. `test-scheduler.py` replays that day and two
other workloads against both designs:

| workload | FIFO | round-robin |
|---|---|---|
| a real day, 2 users, 455 clips | 122 min, 54% busy | **76 min, 83%** |
| one 200-clip batch, a colleague queues 10 behind it | colleague waits 15.9 min | **1.1 min** |
| three users, 100 clips each | 70 min, 42% | **30 min, 90%** |

With one user pushing bulk work, `VEO_CONCURRENCY` is the binding constraint and
no scheduling beats it; what changes is that the person behind them stops paying
for it. `test-scheduler-live.py` then drives the shipped `enqueue`,
`_next_ready` and `submitter` against a temporary database with only the Vertex
call replaced, and asserts the cap is never exceeded and no reservation leaks.

### Where the video goes

When the video lands it is downloaded from the bucket, **deleted there** so it
does not quietly accumulate storage cost on somebody else's bill, written into
`data/in/` as an ordinary job row, and handed to the captions pipeline. Nothing
downstream knows it was generated.

Audio matters more than it looks: with audio off there is nothing for Whisper
to transcribe, so the composer turns auto-captioning off with it rather than
queueing a render that will fail.

### A generated image

One `generateContent` call that returns bytes. No operation to poll, no bucket,
nothing for ffmpeg to do — so instead of a submitter and a poller there is one
worker draining one queue, with backoff on 429/5xx.

What makes it worth having is where the result goes: **straight into the
Library as an ordinary asset.** Edit forty photos with one instruction and they
land beside the originals, ready to pair with voice-overs exactly as an
uploaded picture would be.

### A batch

`POST /api/batches` pairs the *n*th image with the *n*th voice-over — oldest
first, which is upload order — renders the prompt template once per pair, and
inserts every generation row in one transaction. Then the browser is done.

Three properties make it survivable:

- **The prompt is rendered at queue time and stored on the row.** Editing the
  template later does not rewrite a batch that is already running, and what was
  actually sent stays knowable six weeks later.
- **A failure never stops the queue.** The pair is marked `failed`, the reason
  is written onto both the image and the line — so the Library itself tells you
  which image and which sentence went wrong — and the next pair starts.
- **Cancel does not touch anything already sent to Vertex.** That is billed
  either way; pretending otherwise would be a lie told by a progress bar.

`resume_on_boot` re-queues everything that was waiting and picks up operations
that are still running on Google's side. A sweeper re-queues anything left
`queued` that nothing is working on, once a minute, because over an hour-long
batch "the in-memory queue and the table never drift" is not a safe bet.

---

## Data

One SQLite file, WAL mode, `check_same_thread=False`, one connection. No ORM
and no migration framework: `CREATE TABLE IF NOT EXISTS` for the shape, plus an
explicit `_add_columns` list for anything added after a table shipped —
`IF NOT EXISTS` silently leaves an existing table alone, which is a quiet way
to run for months against a schema you think you changed.

| Table | Holds |
|---|---|
| `users` | email, scrypt hash + per-user salt, admin flag, `must_change`, active |
| `sessions` | **hashed** tokens, user, expiry |
| `workspaces` | name and exactly one `owner_id` |
| `google_accounts` | one per user: project, location, bucket, `auth_kind`, and the **sealed** credential |
| `jobs` | a clip: paths, status, dimensions, the word array, render time, output size, downloaded-at |
| `library_assets` | images, with `status` in `unused` / `used` / `failed` |
| `library_texts` | voice-over lines, same status set |
| `prompt_templates` | one Veo prompt template per account |
| `veo_models` | the model catalogue, seeded from `models.json` on boot |
| `generations` | one video generation: model, denormalised prompt, operation name, cost estimate, batch id |
| `image_gens` | one image generation, kept apart from `generations` because none of the long-running machinery applies |

Two schema decisions worth naming:

**`generations.prompt_text` is denormalised on purpose.** History must not shift
under you when a template is edited.

**`image_gens` is a separate table from `generations`** rather than a `kind`
column. The video table is a long-running operation, a bucket and a handoff to
ffmpeg; an image is one call whose result is a Library asset. Sharing the table
would mean a dozen columns that are always NULL on one side.

### The access rule

There is exactly one, and it lives in one function:

```python
db.visible_workspace_ids(user)  # -> workspaces where owner_id == user.id
```

Every list, stat, download, preview, poster, zip, delete, library query, batch
and template read resolves through it. **A workspace has one owner and no
sharing — including for admins.** Admins manage accounts; they do not read
other people's clips. A job id on its own is therefore never enough, and an
unknown workspace answers 404 rather than 403, because there is no reason to
confirm somebody else's exists.

### On disk

```
data/
  jobs.db          SQLite: everything above
  in/              uploaded and generated sources     ─┐ deleted after
  out/             finished renders                    ├─ RETENTION_HOURS
  work/            mp3, ASS, posters, zips in progress ─┘
  library/         images — NOT swept; a library is meant to persist
```

The zip is built into `data/work/` and deleted the moment the response ends —
including when the browser cancels — and swept at boot in case the box died
mid-download.

---

## Front end

Vanilla JavaScript and CSS. No framework, no bundler, no `node_modules`, no
build step: `index.html` loads `ui.js` and `app.js` and that is the whole
toolchain. It is served by the same FastAPI process from `app/static/`.

Three house rules, each of which was a bug first:

- **No `alert`, `confirm` or `prompt`.** They freeze the page and look
  unfinished. Everything goes through a toast or a dialog, and anything
  destructive gets a red confirm button.
- **Errors show the server's own words.** The server writes better messages
  than the browser can guess at, and hiding them behind "Something went wrong"
  costs a support round trip every time.
- **Polling stops when the tab is hidden.** A page left open overnight used to
  make ~7,000 requests for nothing.

A crash in page JavaScript used to be invisible from the server — the page half
works, nothing appears in any log, and the only symptom is a control that does
nothing when clicked. `POST /api/client-error` now reports them, throttled
server-side.
