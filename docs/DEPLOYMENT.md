# Deployment

From a bare Linux box to a working install. Roughly twenty minutes, most of it
waiting for the image to build.

---

## What it needs

| | |
|---|---|
| Host | Any Linux box with Docker and Docker Compose. 2 vCPU / 2 GiB is enough to run it; renders are CPU-bound, so more cores is the upgrade that matters |
| n8n | An existing instance, reachable on a shared Docker network. This stack **never** restarts or rebuilds it |
| nginx | Terminating TLS on the host, with an existing vhost for the domain |
| OpenAI | A key, in an n8n credential. About $0.001 per 10-second clip |
| Google Cloud | Optional, and **per user** — nothing central. See [GOOGLE-CLOUD.md](GOOGLE-CLOUD.md) |

Deliberately a separate Compose project from the n8n stack. It joins n8n's
existing network so the two can talk over container names, but it owns no part
of n8n's lifecycle — `docker compose down` here stops this and nothing else.

---

## 1. Configure

```bash
cp .env.example .env
chmod 600 .env
```

| Variable | Set it to |
|---|---|
| `CAPTIONS_TOKEN` | A long random string. `openssl rand -hex 32` |
| `CAPTIONS_SECRET_KEY` | `python3 -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"` |
| `PUBLIC_BASE` | `https://your-domain/captions` — the public URL, used for download links and to scope the session cookie |
| `N8N_WEBHOOK_URL` | `http://n8n:5678/webhook/reel-captions` — container-to-container |
| `INTERNAL_BASE` | `http://captions-api:8080` — what n8n is told to call back on |
| `RETENTION_HOURS` | 72 by default. Sources and renders are deleted after this |
| `MAX_UPLOAD_MB` | 200 by default. **Keep nginx's `client_max_body_size` at or above it** |

> **`CAPTIONS_SECRET_KEY` is not recoverable.** It seals every user's linked
> Google credential. Lose it and every account has to re-upload their key; the
> app refuses to store one unencrypted rather than silently degrading. Back it
> up with `.env`, and note that rotating it invalidates them all.

## 2. Start the API

```bash
docker compose up -d
docker compose logs -f captions-api      # wait for the uvicorn startup line
```

The build installs ffmpeg and fontconfig, copies in the Montserrat TTF and
**asserts that fontconfig can see it** — `fc-list | grep -i montserrat` is part
of the build, so a missing or misnamed font fails the build rather than
producing videos in the wrong weight.

It binds to `127.0.0.1:8088` only. Never publish it on `0.0.0.0`: a firewall
that admits 80/443 from your CDN is bypassed entirely by an open 8088.

## 3. Put it behind nginx

```bash
sudo ./apply-nginx.sh              # apply
sudo ./apply-nginx.sh --revert     # restore the most recent backup
```

The applier splices `nginx-captions.conf` into the existing vhost after the
first `server_name` line, takes a timestamped backup first, runs `nginx -t`
*before* touching the running server, reloads gracefully, and restores the
backup if the reload leaves nginx unhealthy. It is idempotent — if
`location /captions/` is already there, it says so and exits. The existing
`location /` that fronts n8n is never modified; nginx matches the longest
prefix, so placement in the file does not matter.

**The one line that matters most is `client_max_body_size 200m`.** nginx
defaults to **1 MB**, so without it every single upload 413s. That is the
number one cause of "it doesn't work" on a fresh install.

Also in there: `proxy_request_buffering off` so uploads stream straight to the
app instead of spooling to disk first, and a 600s read timeout so a batch of
long clips cannot 504 mid-render.

## 4. Give n8n the token

```bash
./create-credential.sh
```

Creates one `httpHeaderAuth` credential named `captions-api token`, carrying
`CAPTIONS_TOKEN` as the `X-Captions-Token` header, with a fixed id that
`build-workflow.py` binds to. Additive and reversible — it inserts one row,
restarts nothing, and existing workflows are untouched. Delete it in the n8n UI
to undo.

## 5. Import and activate the workflow

```bash
docker cp workflow/reel-captions.json n8n:/tmp/w.json
docker exec n8n n8n import:workflow --input=/tmp/w.json
```

⚠️ **Import leaves the workflow inactive, and an inactive workflow fails every
upload** with *"could not reach the n8n workflow… Is it activated?"*. Activate
it in the UI, or through the API:

```bash
K=$(docker exec n8n-postgres psql -U n8n -d n8n -At -c \
      "SELECT \"apiKey\" FROM user_api_keys WHERE label='your-key-label'")
curl -s -X POST -H "X-N8N-API-KEY: $K" \
  http://127.0.0.1:5678/api/v1/workflows/ReelCaptions001A/activate
```

The workflow expects an OpenAI credential that already exists on the instance.
Put its id in `workflow/build-workflow.py` (`OPENAI_CRED`) and re-run the
builder, or open the `Transcribe` node once and pick it.

> **What n8n runs is the active history row, not `workflow_entity.nodes`.**
> On n8n 2.x those can differ after a direct database edit, which means the UI
> and every export show your change while the running system keeps the old
> behaviour. Both should agree:
>
> ```bash
> docker exec n8n-postgres psql -U n8n -d n8n -At -c \
>   "SELECT w.active, w.nodes::text = h.nodes::text
>      FROM workflow_entity w
>      JOIN workflow_history h ON h.\"versionId\" = w.\"activeVersionId\"
>     WHERE w.id = 'ReelCaptions001A'"
> ```

## 6. Make the first account

Nobody can sign in yet, so this one step is the shell's:

```bash
./manage.sh create-admin you@example.com 'a-good-password' 'Your Name'
```

Everything after that is in the UI. The rest of the CLI exists for when the UI
cannot reach something:

```bash
./manage.sh list                                 # everyone, and their workspaces
./manage.sh create-user  bob@example.com 'pw' 'Bob'
./manage.sh reset-password bob@example.com 'new-password'
./manage.sh make-workspace bob@example.com 'Client X'
./manage.sh adopt-orphans you@example.com        # rehome clips that lost their workspace
```

New accounts are made to choose their own password on first sign-in, and **no
workspace is created for them** — they land on an empty workspace list and name
their first one themselves. There is no "My clips" and no default of any kind.

## 7. Check it

```bash
curl -s http://127.0.0.1:8088/healthz          # {"status":"ok"}
./test-access.sh                               # 84 checks, creates and deletes its own accounts
./test-e2e.sh                                  # the full media path, writes real frames
```

---

## Changing caption styling later

The whole point of the split. Edit `workflow/ass-generator.js`, then:

```bash
docker run --rm -v "$PWD:/w" -w /w --entrypoint node \
  docker.n8n.io/n8nio/n8n:2.31.7 workflow/test-ass.js   # 36 checks
python3 workflow/build-workflow.py                      # re-embeds it in the JSON
docker cp workflow/reel-captions.json n8n:/tmp/w.json
docker exec n8n n8n import:workflow --input=/tmp/w.json
# re-activate — import deactivates
```

Or, for a one-off, paste the file into the Code node in the n8n editor. The
next clip picks it up; nothing is rebuilt or restarted.

While editing in the n8n editor rather than running the live workflow, point
`N8N_WEBHOOK_URL` at `/webhook-test/reel-captions` and
`docker compose up -d captions-api`.

---

## Operations

```bash
docker compose logs -f captions-api      # what it is doing
docker compose restart captions-api      # safe; affects nothing else
docker compose down                      # stop. n8n is unaffected

du -sh data/*                            # in/ out/ work/ library/
df -h                                    # library/ is not swept; watch it
```

Nothing here holds durable state outside `data/`. Backing up means `data/` plus
`.env` — and they must travel **together**, because a database without
`CAPTIONS_SECRET_KEY` cannot open a single stored credential.

`backup.sh` does the part that cannot be rebuilt: a consistent `VACUUM INTO`
snapshot of `jobs.db`, safe while the app is writing, plus `.env`, into
`backups/` (directory 700, archives 600). Run it from cron; the restore steps
are in its header. The clips and the library are not in it — a copy on the same
disk would not survive the one failure that matters.

### Resource guardrails, all deliberate

- `cpus: 1.0` in Compose plus `-threads 1` on ffmpeg — one full core is always
  left for whatever else the box runs.
- One render at a time, one zip at a time.
- `mem_limit: 900m` — an unbounded ffmpeg would otherwise be the whole host's
  problem; this makes the container the only casualty.
- Zip pages are dropped from the page cache as they are written. Measured
  before that change: a single 540 MB zip walked the container from 118 MB to
  its 899 MB cap, purely in cache. After: 44 MB.
- ffmpeg runs at `nice -n 10`.

If you run this alongside other containers on a small box, check that the sum
of the memory limits is actually less than RAM — and give the machine swap. A
box whose limits overcommit RAM looks healthy right up until it stops
responding, and with no swap there is nowhere for a spike to go.

---

## When it does not work

| Symptom | Cause |
|---|---|
| `413` on upload | `apply-nginx.sh` was not run, or was reverted. nginx defaults to 1 MB |
| Job stuck on `queued` forever | The workflow is not active in n8n |
| `could not reach the n8n workflow` | Same, or the webhook path no longer matches `N8N_WEBHOOK_URL` |
| `401` from the sidecar | The n8n credential's token does not match `CAPTIONS_TOKEN`. Re-run `create-credential.sh` |
| Captions render in Regular weight | The font was replaced with a **variable** TTF. libass renders those at their default instance. It must be a static ExtraBold |
| Captions in the wrong place | Rotation metadata. Compare the `width`/`height` the job reports against the clip as it plays |
| Clips `failed` with `The service is receiving too many requests from you` | That is n8n's wording for **any** HTTP 429 from the transcription call, including an OpenAI account with no credit left. The real reason is in `error.description` of the n8n execution. Fix the account, then `./retry-failed-captions.py` puts the failed clips back through captioning without regenerating them |
| `507` on **Download all** | The zip needs the batch's size again in `data/work/`. Clear finished clips, or take it in two goes |
| Credentials refuse to store | `CAPTIONS_SECRET_KEY` is unset or not valid base64 of 16/24/32 bytes. It refuses rather than storing plaintext |
| Everything works, one feature is silently dead | A background task died. `docker compose logs captions-api \| grep -E '\[render\]\|\[veo\]\|\[image\]\|\[purge\]'` |
