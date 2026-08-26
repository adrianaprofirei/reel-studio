# Google Cloud

Generation runs on **each person's own Google Cloud account and bills to
them.** There is no shared key and no central spend.

That is also why this code lives in the API container rather than in n8n: n8n
credentials are instance-wide — one key for everybody — which is exactly wrong
for a tool where a colleague's forty-clip batch should land on a colleague's
invoice.

---

## Linking an account, once

**Settings → Google Cloud.** Two kinds of credential are accepted and the page
takes either. Both are validated the moment they are pasted, before anything is
stored.

### Your own login (ADC) — the short way

No service account, no roles, no key file to look after. Whatever you can do in
the console, this can do.

1. A GCP project with billing attached
2. Enable the **Vertex AI API** on it
3. On **your own machine** — not the server, which has no browser and no
   `gcloud`:

   ```bash
   gcloud auth application-default login
   gcloud auth application-default set-quota-project YOUR_PROJECT
   ```

4. Upload the file it wrote:
   `%APPDATA%\gcloud\application_default_credentials.json` on Windows,
   `~/.config/gcloud/application_default_credentials.json` elsewhere

**That second command matters more than it looks.** A user token is valid
against every project you can reach, so Google will not act on it until you
nominate one to bill — it goes out as `x-goog-user-project` on every call.
Without it you get a 403 whose text mentions none of this. If the file has no
`quota_project_id`, fill the **Project** field on the page instead.

### A service account key — the long way

Better if the credential will be long-lived, because it is scoped to two roles
instead of to all of you:

1. A service account with **`roles/aiplatform.user`** on the project
2. **Keys → Add key → JSON**, upload the file
3. If you want a bucket (see below), also **`roles/storage.objectAdmin` on that
   bucket only**

> **Keep either one narrow.** Never grant a service account Owner or Editor.
> And note that an ADC login *is you* — it can do anything your account can, in
> every project it can reach, which is strictly more than a scoped key. Revoke
> one with `gcloud auth application-default revoke`, or from **Google Account →
> Security → Third-party access**.

### The commonest wrong file

An **OAuth client** — the thing you download from *APIs & Services →
Credentials*. It is not a credential for anybody; it is the app identity you
would log in *through*. The upload detects it by shape and says so, because the
generic "invalid credential" message sends people back to the same page to
download the same wrong file.

### A bucket is optional

Veo and the image models work without one: with a bucket, Veo writes the file
there and it is downloaded and then **deleted** so it does not quietly
accumulate storage cost; without a bucket the video comes back inline as
base64. Inline is worse for very large clips, but it removes an entire setup
step — no bucket to create, no storage role to grant — which is the difference
between a colleague getting started in two minutes and not getting started.

The Gemini video surface is the exception: its `response_format` carries a
`gcs_uri`, so that model needs a bucket. See *Known limitations*.

### Check connection

Tells you what is wrong rather than returning a 403 and leaving you to guess.
Each step comes back with its own verdict, a fix, and where relevant a deep
link into Cloud Console and a button to do it for you:

| Step | Notes |
|---|---|
| Credential is usable | Fails here if it was revoked or deleted |
| Vertex AI API enabled | Offers to enable it. Not being *able to check* is treated as "will find out on first use", not as a failure — reading service state needs its own permission |
| Output bucket exists | Skipped, and reported as fine, when there is no bucket |
| Bucket is writable | Actually writes a probe object and deletes it. "The bucket exists" and "you can write to it" are different permissions |
| Interactions API reachable | Asked with a **deliberately empty body**, so nothing is generated and nothing is billed. Any 400 *other than* `RESOURCE_PROJECT_INVALID` means the project is accepted and the complaint is about the empty body — which is the answer we want |

That last check exists because Veo does not use the Interactions API at all, so
every other step can pass green while Gemini models are refused outright.

### Storage

Either credential is sealed with **AES-GCM** before it is written, with the
user id as additional authenticated data — so a row lifted onto another user's
account does not open — and it is **never returned by the API**. The settings
page shows only which account it belongs to and which project.

The sealing key is `CAPTIONS_SECRET_KEY` in the environment, never in the
database. Losing the database alone gives an attacker nothing usable; losing
the key means everyone re-uploads.

---

## Two Google surfaces, one picker

The models in the picker are not all reached the same way. The catalogue's
`api` column decides, so adding a model is a data change:

| | `api: "veo"` | `api: "gemini"` |
|---|---|---|
| Call | `{model}:predictLongRunning` | `v1beta1/…/interactions` |
| Collect | `fetchPredictOperation` | `GET …/interactions/{id}` |
| Output | your bucket, or inline | `gcs_uri` on the response format |
| Region | your credential's | `global` |
| Options | length, shape, resolution, audio | length and shape; resolution is the model's |

Both are long-running and both leave a name behind, so one submitter and one
poller drive them and only the collect step branches. The same credential works
for both.

**Gemini Omni Flash is not reachable through `generateContent`.** Asking it
directly says so in as many words: *"…is only supported in the Interactions API
and cannot be called directly via generateContent."*

**The image models are the other way round.** They run on `generateContent` at
`global` — *not* the Interactions API, which refuses them the moment an image
is among the inputs (`Unsupported model interaction`), and editing an existing
picture is the main thing they are for.

**A model's options are per-select, not all-or-nothing.** Omni Flash takes a
length and a shape but chooses its own resolution, so the composer hides only
the resolution control and says which choice the model is making for you.
Treating them as one block is how this first shipped, and it left the composer
with nothing settable at all.

**`global` is not a region prefix.** The host is the bare
`aiplatform.googleapis.com`, and getting that wrong produces a 404 that reads
exactly like a wrong model id. Veo 404s at `global` and Omni Flash 404s at
`us-central1`, so the two genuinely cannot share a region — verified against a
live project by POSTing an invalid body and reading the status: **400 means the
model is there, 404 means it is not**, with a known-good model as the control.

---

## Do not trust the discovery document

This cost a day, and it is the single most useful thing in this file.

The published `v1beta1` **discovery document** advertises a `CreateInteraction`
method at **`interactions:create`**, taking a nested protobuf envelope
(`{"interaction": {"modelInteraction": …}}`) with SCREAMING_ENUM values. Every
field name in it validates. It is also **wrong**: that path answers
`400 RESOURCE_PROJECT_INVALID` for every model, in every region, with the
project id and the project number alike.

That error reads exactly like *"your project has no access to this preview"* —
convincingly enough to justify a support request asking for an allowlist that
was never needed. What it actually means is *the project id in this URL was not
accepted*, and a URL that does not exist produces it just as readily.

The endpoint that works is the flat one the Gemini API documents:

```http
POST v1beta1/projects/{project}/locations/global/interactions
{
  "model": "gemini-omni-flash-preview",
  "input": [ {"type": "text",  "text": "…"},
             {"type": "image", "mime_type": "image/jpeg", "data": "<base64>"} ],
  "response_format": [ {"type": "video", "delivery": "uri",
                        "gcs_uri": "gs://your-bucket/prefix/",
                        "aspect_ratio": "9:16", "duration": "10s"} ],
  "generation_config": {"video_config": {"task": "image_to_video"}},
  "background": true
}
→ 200 {"id": "video-…", "status": "in_progress"}

GET v1beta1/projects/{project}/locations/global/interactions/{id}
→ {"status": "completed",
   "steps": [ …, {"type": "model_output",
                  "content": [{"type": "video", "uri": "gs://…/x.mp4"}]} ]}
```

Values are lowercase strings — `text_to_video`, `9:16`, `uri` — not enum
constants. Ask for a bad one and the API lists the valid set, which is the
cheapest documentation available:

- `task` → `text_to_video`, `image_to_video`, `reference_to_video`, `edit`, `extend`
- `type` → `text`, `image`, `audio`, …

> **Probe this API only with bodies you are certain it refuses.** A request with
> an unknown *field* is rejected for free. A request that is merely wrong — an
> image `uri` pointing at a bucket that does not exist, say — is **accepted**,
> and starts a billable generation. Two were started this way by accident while
> the shape was being worked out; one completed.

---

## Cost

Shown per model on the picker cards, and totalled for the whole batch next to
the button. Roughly, for an 8-second reel:

| | per second | 8s reel |
|---|---|---|
| Gemini Omni Flash | ~$0.10 (est.) | ~$0.80 · **$1.00 at 10s** |
| Veo 3.1 Lite | ~$0.05 | ~$0.40 |
| Veo 3.1 Fast | ~$0.10 | ~$0.80 |
| Veo 3.1 | ~$0.40 | ~$3.20 |
| Veo 3 | $0.50 silent / $0.75 with audio | $4.00 / $6.00 |

Captioning adds ~$0.001. **300 reels is roughly $120 on Lite or $1,800 on Veo 3
with audio**, which is exactly why the estimate is rendered in front of the
button rather than in a docs page nobody reads mid-batch.

⚠️ **Verify these before relying on them.** They live in `app/models.json`,
which is *data*: correct `usd_per_second` / `audio` / `audio_surcharge` there,
restart the container, and both the cards and the estimate follow. No code
change. Sources disagreed at the time of writing about whether the 3.1 Fast and
Lite tiers include native audio in their rate — check
[Google's pricing page](https://cloud.google.com/vertex-ai/generative-ai/pricing).

Image models carry `kind: "image"` and are priced per image rather than per
second. Those prices are estimates from secondary sources; Google publishes by
resolution.

---

## Quotas

Default per-project Veo quota is low, and a big batch will hit it. Two caps
exist for that reason, and neither is protecting this server:

- `VEO_CONCURRENCY` (default 4) in-flight video generations per user
- `IMAGE_CONCURRENCY` (default 2) image calls per user

A **429 means "too fast", not "no"**, so retryable statuses (429, 500, 502,
503, 504) back off — 8s, 16s, 32s, 64s, 120s, 120s — for up to
`IMAGE_MAX_ATTEMPTS` tries. Treating a rate limit as a failure turned a batch
of seventeen into fifteen dead pictures once; that is what the backoff is for.

Raising real throughput means raising the quota in Cloud Console, not raising
these numbers.

---

## Known limitations

- **The Gemini video surface always sends a `gcs_uri`.** With no bucket linked
  it will send `gs:///`. Veo and the image models fall back to inline bytes;
  this one does not. Link a bucket before using it, or add the guard.
- **Omni Flash durations are unconfirmed except 10s.** Every source agrees 10
  is the maximum and is supported, and a real run billed 57,920 output video
  tokens — exactly ten seconds' worth. Sources disagree on the rest: one says
  the accepted lengths are effectively an enum of 3/5/10 and that 4, 6 and 8
  second requests *error*; another lists 4/6/8/10. The wire field is a
  free-form duration string, so a bad value is not caught by the API — the
  model rejects it at generation time. The catalogue offers 4/6/8/10, so **if
  one of the shorter three complains about duration, that is why**: set
  `durations` to `"3,5,10"` in `app/models.json` and restart. Veo is
  unaffected; its list is 4/6/8 and it refuses 10.
- **Two of the Veo 3.1 model ids are still on preview names** and have not been
  confirmed against a live project. A wrong id is a 404 from Vertex, not a
  validation error here, so it surfaces only when somebody spends time
  generating.
