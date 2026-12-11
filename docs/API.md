# API reference

91 routes. Everything a browser touches needs a **session cookie**; three
callbacks need the **service token** instead and can reach nothing else.

Base URL is `PUBLIC_BASE` — e.g. `https://your-domain/captions`.

---

## Conventions

- Every job, library, generation, batch and template route takes an optional
  **`workspace_id`**. Without it you get your first workspace, or `400` if you
  have none.
- **A workspace you do not own answers `404`**, never `403`.
- Errors are `{"detail": "a sentence meant for a person"}`. The front end shows
  the server's words rather than guessing at its own.
- Timestamps are float epoch seconds.
- Ids are 16 hex characters, and the server rejects anything else in a path.

## Statuses

```
clip         uploading → preparing → queued → transcribing → queued_render
                                   → rendering → done                 └─► failed
generation   queued → submitting → generating → downloading → done    └─► failed
image        queued → working → done                                  └─► failed
library row  unused → used                                            └─► failed
```

---

## Driving it from a script

Post to the API, **not to the n8n webhook** — that exists only so this service
can hand a job to n8n, it requires the service token, and it cannot read
anything back. Sign in and keep the cookie:

```bash
BASE=https://your-domain/captions
JAR=$(mktemp)

curl -s -c "$JAR" -X POST "$BASE/api/login" \
  --data-urlencode 'email=you@example.com' --data-urlencode 'password=…'

WS=$(curl -s -b "$JAR" "$BASE/api/me" \
     | python3 -c "import sys,json;print(json.load(sys.stdin)['workspaces'][0]['id'])")

JOB=$(curl -s -b "$JAR" -F "files=@reel.mp4" -F "workspace_id=$WS" "$BASE/api/jobs" \
      | python3 -c 'import sys,json;print(json.load(sys.stdin)["accepted"][0]["job_id"])')

while true; do
  S=$(curl -s -b "$JAR" "$BASE/api/jobs/$JOB" \
      | python3 -c 'import sys,json;print(json.load(sys.stdin)["status"])')
  echo "$S"; [[ "$S" == done || "$S" == failed ]] && break; sleep 3
done

curl -s -b "$JAR" -o reel-captioned.mp4 "$BASE/api/jobs/$JOB/download"
```

---

## Session and account

| | |
|---|---|
| `POST /api/login` | Form `email`, `password`. Sets the session cookie |
| `POST /api/logout` | Ends this session |
| `GET /api/me` | Who you are, whether you must change your password, and your workspaces |
| `POST /api/me/password` | Change your own. Required on first sign-in |
| `POST /api/client-error` | Front-end crash reporting, throttled server-side |

## Workspaces

| | |
|---|---|
| `GET /api/workspaces` | Yours, with clip counts and live working/ready/failed badges |
| `POST /api/workspaces` | `{name}` |
| `PATCH /api/workspaces/{id}` | Rename |
| `DELETE /api/workspaces/{id}` | Remove it and everything in it. Having none is a normal state |

`PATCH /api/workspaces/{id}` also takes `caption_style`: the style new clips in
that workspace are burned in. `null` is classic, and an unknown key is refused.

## Clips

| | |
|---|---|
| `POST /api/jobs` | Multipart `files=@…`, any number. Returns `accepted[]` with job ids and `rejected[]` with reasons |
| `GET /api/stats` | Counts, queue depth, ETA, rendered bytes, average render time, disk free |
| `GET /api/jobs` | Paged. `limit`, `offset`, `status` (also `busy` and `ready`), `q` matches the filename, `sort` is one of `new`/`old`/`name`/`big`/`small`/`slow` |
| `GET /api/jobs/{id}` | One clip |
| `GET /api/jobs/{id}/poster` | Thumbnail. For a captioned clip it is taken from the **rendered** output, so it shows the actual captions; a clip with captions off gets one from the clip itself |
| `GET /api/jobs/{id}/preview` | Inline and seekable (Range). Does **not** mark it downloaded |
| `GET /api/jobs/{id}/download` | The finished mp4. Marks it downloaded |
| `DELETE /api/jobs/{id}` | Drops the row and its files |
| `DELETE /api/jobs` | Bulk: `scope=all\|done\|downloaded\|failed`, or `ids=a,b,c` |
| `GET /api/download.zip` | `scope=all` (default), `scope=new` for only the uncollected, or `ids=a,b,c` |

### The zip

Store-only **ZIP64**, built to a temp file rather than streamed, and
serialised — one at a time across the whole instance.

Streaming a zip means data descriptors, because entry sizes are not known when
the local headers go out, and Windows Explorer handles those badly: it silently
extracts only the first handful of entries. Writing to a seekable file puts the
real size and CRC in every local header, so every extractor reads it and the
browser gets a `Content-Length` and a real progress bar.

A zip only ever contains clips that have **finished rendering**, so starting one
mid-run asks first and says how many it would leave out — a short archive is
otherwise indistinguishable from a broken one.

Answers `507` when there is not enough disk for the temp copy.

## Captions

| | |
|---|---|
| `GET /api/jobs/{id}/transcript` | The words the current render was built from, and whether they can be edited |
| `POST /api/jobs/{id}/recaption` | `{words?: [{text,start,end}], style?}` — re-burn from corrected words, or from the stored ones when `words` is left out (`409` if there are none), optionally in another style. Skips transcription, so it costs nothing at OpenAI |
| `POST /api/jobs/restyle` | `{job_ids, style}` — up to 500 clips burned again in one style from their stored words, each through the same path as one re-render → `{queued, skipped}` |
| `GET /api/caption-styles` | `{default, styles: [{key, name, blurb, …}]}` — the catalogue the picker shows, with each style's poster and preview video |
| `GET /static/styles/{name}` | Those previews: a fixed list of names, cached for a day |

`recaption` is deliberately more permissive than the ✎ button: it needs a
*source*, not a stored transcript, so a script can caption an old clip by
supplying words of its own.

## Library

Images and voice-overs share a shape: paged, filtered, and every response
carries `counts` on the same request as the rows, so the numbers and the list
can never disagree.

| | |
|---|---|
| `GET /api/library/photos` | `status` (`unused`/`used`/`failed`), `q`, `sort`, `limit`, `offset` |
| `POST /api/library/photos` | Multipart upload, hundreds at a time |
| `GET /api/library/photos/{id}/file` | The image |
| `DELETE /api/library/photos/{id}` · `DELETE /api/library/photos` | One, or `ids=`/`scope=` |
| `GET /api/library/voiceovers` | Same filters |
| `POST /api/library/voiceovers` | One line, `lines: [...]`, or `split: true` to break a paste on blank lines — one paste becomes forty entries, which is how a script actually arrives |
| `PATCH`/`DELETE /api/library/voiceovers/{id}` | Edit the text, or set `status` |
| `GET`/`POST /api/library/texts`, `PATCH`/`DELETE /api/library/texts/{id}` | The same rows under their storage name |
| `GET /api/library/{photos\|voiceovers}/ids` | Just the ids matching a filter — for select-all across pages |
| `POST /api/library/{photos\|voiceovers}/reset` | Back to `unused`: `{"ids": [...]}` or `{"scope": "failed"}` |

**Nothing is ever deleted by the pipeline.** A clip that lands marks both its
image and its line `used`; a clip that fails marks both `failed` and writes the
reason on the row, so the Library itself tells you which image and which
sentence went wrong. Tick the failures, **Mark unused**, and they are back in
the pool.

## Prompt template

Resolution is **workspace → account → built-in**, and the composer always names
which of the three is in force.

| | |
|---|---|
| `GET`/`PUT`/`DELETE /api/template` | The account-wide one |
| `GET`/`PUT`/`DELETE /api/workspaces/{id}/template` | This workspace's own. `DELETE` goes back to inheriting |
| `POST /api/template/preview` | Renders one, showing exactly what Vertex would receive |

One `{{Voice-over}}` placeholder, matched loosely — `{{voice over}}`,
`{{Voice-Over}}`, `{{voiceover}}` and `{{VOICE_OVER}}` all count, so retyping it
from memory does not silently produce a prompt with no slot in it. Saving is
refused if the placeholder is missing, or if there are two of them (two would
speak the same line twice).

Substitution is **literal**, not `str.format` and not an f-string: a real Veo
prompt is full of braces, percent signs, quotes and newlines, and every
templating call that understands those would either throw or quietly rewrite
the text.

## Generation

| | |
|---|---|
| `GET /api/models` | The catalogue: ids, labels, prices, durations, resolutions, aspect ratios, and which options each model actually lets you set |
| `POST /api/generations` | One clip: model, prompt, optional reference image, length, shape, resolution, audio |
| `GET /api/generations` | Paged, per workspace |
| `GET /api/generations/{id}` | One, with `error` and `error_hint` when it failed |
| `POST /api/generations/{id}/retry` | Re-run without retyping |
| `DELETE /api/generations/{id}` | |
| `POST /api/images` | Text-to-image, or edit an existing Library asset. Output lands **in the Library** as an ordinary asset |
| `GET /api/images` | Paged |
| `POST /api/images/{id}/retry` · `POST /api/images/retry-failed` | |
| `DELETE /api/images/{id}` | |

## Batches

| | |
|---|---|
| `POST /api/batches/plan` | What a batch **would** do, costed, without queueing it |
| `POST /api/batches` | Queue every pair. `image_ids`/`voice_ids` to choose exactly, omit both for all unused |
| `GET /api/batches` | Progress per batch, paged. `any_working` covers the whole workspace, not just the page you are looking at |
| `POST /api/batches/{id}/cancel` | Drop what has not started. Deliberately does **not** touch anything already sent to Vertex — that is billed either way |
| `POST /api/batches/{id}/retry` | Re-queue what failed |

Pairing is the *n*th image with the *n*th voice-over, oldest first, which is
upload order. Uneven sides are reported rather than hidden: 40 images and 37
lines makes 37 pairs and says "3 images left over". 500 pairs is the ceiling on
one call.

## Long reels

| | |
|---|---|
| `POST /api/longreels/split` | `{text, max_chars?}` → `{segments, max_chars}` — a script cut into clip-sized lines at sentence ends, a long sentence at a comma or a space. `max_chars` defaults to 130, clamped to 40–400 |
| `POST /api/longreels` | `{mode: "generate", photo_id, segments, editor, options, title?}` plus the generation settings a single clip takes (model, length, resolution, audio…): one clip per line, all from one photo. Or `{mode: "combine", job_ids, editor, options, title?}`: 2–30 finished clips joined. Either way → `{id, status}` |
| `GET /api/longreels` | `?workspace_id&limit&offset` — newest first, with progress per clip and, for each refused clip, its line and the model's reason (`failed_parts`) |
| `GET /api/longreels/{id}` | One reel, the same shape |
| `GET /api/longreels/clips` | `?ids=` — what the combine dialog shows for each picked clip, its spoken line included |
| `POST /api/longreels/{id}/retry` | Failed clips are made again; a reel whose clips are fine but whose cut failed is assembled again |
| `POST /api/longreels/{id}/parts/{gen_id}` | `{text}` — a refused clip gets a new line, swapped into its own prompt, and only it is made again |
| `POST /api/longreels/{id}/reassemble` | `{editor?, options?}` — the same clips cut again as a new clip, so two cuts can be compared |
| `POST /api/longreels/{id}/cancel` | Clips not yet sent to the model are cancelled |
| `DELETE /api/longreels/{id}` | The record goes. A finished reel is an ordinary clip and stays in Clips |

`editor` is `rules` (free) or `gemini`. `options` takes `zoom`, `shorten_pauses`,
`captions` and `pause_max`. A reel is at most 30 clips and 280 seconds.

## Google Cloud

| | |
|---|---|
| `GET /api/google` | Which account is linked and which project. **Never the credential** |
| `POST /api/google` | Upload a service account key or an ADC file. Validated, then sealed |
| `POST /api/google/check` | Runs the connection checks, each with its own verdict, fix and console link |
| `POST /api/google/enable-api` | Turns on the Vertex AI API for the project, if the credential may |
| `DELETE /api/google` | Unlink |

## Admin

Admins manage **accounts**, not content. These endpoints expose counts; they
cannot reach anybody's clips.

| | |
|---|---|
| `GET /api/admin/users` | Everyone, with workspace and clip counts |
| `POST /api/admin/users` | Create, with a starting password they must change |
| `PATCH /api/admin/users/{id}` | Reset a password (ends their sessions), disable, or promote |
| `DELETE /api/admin/users/{id}` | Removes their workspaces and clips too |

## Service callbacks

The only three routes the token reaches, and the only three it needs.

| | |
|---|---|
| `GET /api/jobs/{id}/audio` | The extracted mp3 |
| `POST /api/jobs/{id}/burn` | `{ass, words, ...}`. Queues the render and answers **202 immediately** |
| `POST /api/jobs/{id}/fail` | `{error}` from any node's error output |

## Pages and health

| | |
|---|---|
| `GET /healthz` | `{"status":"ok"}` — the container healthcheck |
| `GET /` · `/login` · `/settings` · `/admin` | The four HTML pages |
| `GET /static/{name}` | `app.js`, `app.css`, `ui.js` |
