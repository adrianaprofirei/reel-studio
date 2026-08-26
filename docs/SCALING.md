# Scaling and extending

Two questions: **what breaks first**, and **what do I change to add more of
something**. Both have concrete answers, because the limits were measured
rather than guessed.

---

## What breaks first, in order

### 1. Render throughput — the real ceiling

One ffmpeg encode at a time, ~9s for a 720×1280 clip and ~14s at 1080×1920 on
one core. That is roughly **250–400 clips a day** per box if you want them the
same day, and 300 clips is 45–70 minutes of continuous encoding.

Nothing else in the pipeline is close: an n8n execution is 3.8s average
regardless of queue depth, and transcription is a network call.

**Raise it by adding cores, in this order:**

1. `cpus: 2.0` in `docker-compose.yml` and drop ffmpeg's `-threads 1`. On a
   4-core box this roughly halves the per-clip time — libx264 scales well to
   2–4 threads and poorly beyond.
2. Run more than one render consumer. `_render_worker` is a single-consumer
   `asyncio.Queue`; starting *N* of them in the lifespan is a two-line change.
   Each concurrent encode wants its own core, and a `mem_limit` that allows for
   it.
3. Hardware encoding. `-c:v h264_nvenc` or QSV on a box that has it takes a
   14-second burn to about two seconds. The subtitle filter still runs on CPU,
   so expect 3–5×, not 10×.

Do **not** raise concurrency without raising cores. The queue exists so that
uploading 300 clips does not start 300 encoders on a 2-core box, which is a
guaranteed way to make every clip slow instead of making one clip fast.

### 2. Disk

~8 MB per clip in and out, so a 300-clip batch is ~2.4 GB, and **the zip needs
the batch's size again** in `data/work/` while it builds. `RETENTION_HOURS`
(72 by default) is the pressure valve.

`data/library/` is **not** swept — the point of a library is that it persists —
so that is the directory that grows without bound. Watch it.

### 3. SQLite writers

WAL mode, one connection, one process. Readers never block, writers serialise.
At this workload that is not close to a limit: writes are one row per state
transition, and `last_seen_at` is throttled to once a minute per user for
exactly this reason.

It becomes a limit the moment you run **more than one process**, which is the
same threshold at which several other things break — see below.

### 4. Anything held in process memory

Three things live in the uvicorn process rather than in the database, and all
three are correct for one container and wrong for two:

| | Consequence of a second replica |
|---|---|
| The login throttle (`_FAILS` dict) | 8 attempts *per replica*, and it resets on restart |
| The render queue | Two workers, two queues, and no coordination over which encodes what |
| The generation and image queues | Same — though the **sweeper already fixes this**, because the database is the queue of record and the in-memory queue is only a nudge |

That third row is the interesting one: the generation pipeline was written so
that a restart mid-batch is a non-event, and the same property is what would
make it safe to shard across processes. The render queue was not, because there
is exactly one ffmpeg slot by design.

---

## Going multi-box

The order to do it in, and what each step costs:

**Step 1 — split rendering off.** The API becomes stateless-ish and a render
node does nothing but pull from a queue. This is the highest-value change and
the one the architecture is already shaped for: `/burn` returns 202 and renders
from a queue, so replacing that queue with a real broker changes one file.

**Step 2 — shared storage.** `data/in`, `data/out` and `data/library` become
object storage (S3, GCS, MinIO). Paths in the database are already opaque
strings, so this is a media layer swap, not a schema change. `media.py` is the
only module that touches ffmpeg and the filesystem together.

**Step 3 — Postgres instead of SQLite.** No ORM to fight, but the SQL is
sqlite3-flavoured: `?` placeholders, `INSERT OR IGNORE`, `REAL` timestamps.
Budget a day, and note that `db.py` is the only module that opens a connection.

**Step 4 — move the throttle and sessions to Redis.** Sessions are already
tokens hashed into a table, so they survive the move unchanged; the throttle is
the one that genuinely needs the shared store.

**What does not need to change:** the n8n side. It is already stateless — the
workflow holds no state between executions, and n8n itself scales by adding
workers with `EXECUTIONS_MODE=queue`.

---

## Adding things

### A generation model

`app/models.json`, one entry. Restart. **No code change** — the same file
drives the picker cards, the option controls and the cost estimate:

```json
{
  "id": "veo-3.1-generate-preview",
  "label": "Veo 3.1",
  "api": "veo",                  // "veo" | "gemini" — which surface
  "location": null,              // null = the credential's region; "global" for Omni Flash
  "usd_per_second": 0.40,
  "audio": 1,
  "audio_surcharge": 0.0,
  "max_seconds": 8,
  "durations": "4,6,8",          // empty = the model decides
  "resolutions": "720p,1080p",   // empty = the model decides, and the control is hidden
  "aspect_ratios": "9:16,16:9",
  "supports_image": 1,
  "kind": null                   // "image" for the image models, priced per image
}
```

An empty `durations`/`resolutions`/`aspect_ratios` means *the model chooses*,
and the composer hides that control and says so rather than offering a setting
that will be ignored.

A wrong model id is a **404 from Vertex**, not a validation error here, so it
only shows up when somebody spends time generating. Check a new one cheaply by
POSTing a deliberately invalid body and reading the status: 400 means the model
is there, 404 means it is not.

### A whole new generation provider

`gcloud.py` is the only module that knows Google exists. A second provider
means a module with the same five functions — `submit`, `poll`, `fetch_output`,
`check`, `identify` — and a branch in `generate._submit_one` on the catalogue's
`api` column, which is already how the two Google surfaces are told apart.

The parts that are provider-agnostic and stay untouched: the queue, the
sweeper, the resume-on-boot, the batch bookkeeping, the credential sealing, the
handoff into the captions pipeline.

### A caption language

Nothing needs adding. Whisper auto-detects, and the ASS is Unicode throughout.

The two things to check for a script you have not used before:

1. **The font.** Montserrat covers Latin and Cyrillic and nothing else. For
   Greek, Arabic, Hebrew, or CJK, add the face to `fonts/`, copy it in the
   Dockerfile, and change `STYLE.fontFamily`. The build already asserts
   fontconfig can see the family, so a missing font fails the build rather than
   the render.
2. **`maxChars: 16`.** It is tuned for Latin word lengths. CJK wants a much
   lower number, German a higher one.

To pin the language rather than auto-detect — noticeably more accurate on
short, noisy or music-heavy audio — add a `language` form field to the
`Transcribe` node.

### A caption style, or several

One `STYLE` object today. Making it per-workspace means passing a style id in
the webhook payload and selecting inside `Build Captions` — the generator is
already a pure function of `(words, width, height, STYLE)`, so this is a
parameter, not a refactor. See [CAPTIONS.md](CAPTIONS.md).

### A pipeline step

Anything between transcription and burn-in is an n8n node, which is the whole
reason the split exists: translation, profanity filtering, a keyword pass, a
second model's opinion. Add the node, re-run `build-workflow.py`, re-import,
re-activate. No container is rebuilt.

Anything that touches *files* is Python, in `media.py`.

### More people

Accounts, workspaces, isolation and the admin panel are already there and
tested. The per-user Google credential model means adding a colleague adds
their quota and their invoice, not yours — which is the property that makes
"more people" a non-event rather than a capacity plan.

---

## The cost curve, which is not the compute curve

| 300 reels | |
|---|---|
| Generation, Veo 3.1 Lite | **~$120** |
| Generation, Veo 3 with audio | **~$1,800** |
| Transcription | ~$0.30 |
| Rendering | 45–70 minutes of one core |

Generation dominates by three orders of magnitude. That asymmetry is why the
estimate is rendered next to the button, why the catalogue is data you can
correct without a deploy, why `POST /api/batches/plan` exists to price a batch
before queueing it, and why cancelling a batch deliberately does not claim to
un-bill what Vertex has already started.

The engineering lesson is that **the expensive resource is not the one the
architecture is protecting**. All the concurrency caps, the single render slot
and the memory limits exist to keep a small box alive; the money is spent
somewhere else entirely, by somebody else's quota, and the only meaningful
control over it is showing the number before the click.
