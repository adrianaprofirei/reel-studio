# Security

Two threat models sit side by side here, and they need different answers.

1. **The n8n webhook is on a public URL.** Anything on the internet can POST to
   it, so the workflow is written as if something hostile will.
2. **Several people share one instance.** A workspace must be unreachable by
   everyone except its owner, including by an admin.

---

## The two kinds of caller, and why they never overlap

| | Service token | User session |
|---|---|---|
| Who | n8n, and only n8n | A signed-in person's browser |
| Carried as | `X-Captions-Token` header | `captions_session` cookie |
| Can reach | Exactly three callbacks: `GET /audio`, `POST /burn`, `POST /fail` | Every browser route, scoped to workspaces they own |
| Cannot | List, read, download, zip, or delete **anything** | Drive the pipeline callbacks |

That separation is the point. The token sits in an n8n credential, visible to
anyone who can open the n8n editor, so it must not be a key to anybody's
library. And a stolen browser session must not be able to inject a rendered
video into somebody's job.

The test suite asserts both directions: 72 attempts to reach data across that
line — including as an admin, and including with the service token — every one
refused, plus the inverse check that the token *is* still accepted on the three
callbacks it is for.

## Workspace isolation

One rule, one function:

```python
db.visible_workspace_ids(user)   # workspaces where owner_id == user.id
```

Every list, stat, download, preview, poster, zip, delete, library query, batch,
generation and template read resolves through it. A job id on its own is
therefore never enough to reach a clip.

- **A workspace has exactly one owner.** There is no membership, no sharing, and
  no grant mechanism to abuse — including for admins. "Private, except an admin
  can read it" is not private.
- **Admins manage accounts, not content.** The admin panel shows counts.
- **An unknown workspace answers 404, never 403.** There is no reason to confirm
  that somebody else's workspace exists.
- Deleting an account removes every workspace it owns and every clip in them,
  because there is nobody else those could belong to now.

## Passwords and sessions

| | |
|---|---|
| Hashing | **scrypt**, n=2¹⁴, r=8, p=1, 32-byte output, **per-user salt** — ~60 ms and ~16 MB per attempt |
| Minimum | 10 characters, no leading or trailing space |
| Session tokens | 32 bytes from `secrets.token_urlsafe`, **stored SHA-256 hashed** — a dump of the sessions table yields nothing usable |
| Cookie | `HttpOnly`, `SameSite=Lax`, `Secure` whenever `PUBLIC_BASE` is https, **path-scoped** to the app's prefix, 14 days |
| Brute force | 8 failures per email+IP within 15 minutes, then locked out |
| Login errors | Identical whether the email exists or not |
| First login | New accounts must choose their own password before anything else |
| Password reset | Ends every open session for that account |
| Comparisons | `hmac.compare_digest` / `secrets.compare_digest` throughout |

`last_seen_at` is written at most once a minute per user, not per request.
Writing on every request meant a write every 1.8 seconds per open tab, and an
uncommitted one leaves a transaction open that blocks every other writer on the
database.

## CSRF

`SameSite=Lax` already blocks cross-site POSTs, but browsers differ, so every
unsafe method also gets an explicit `Origin`/`Referer` check against
`PUBLIC_BASE`. A request with no origin header at all — curl, a script — is
allowed through, because the session cookie is still required and scripting the
API with your own session is a supported thing to do.

## Stored Google credentials

The one genuinely dangerous thing in the database. A key is somebody's cloud
account attached to somebody's billing.

- **AES-GCM**, keyed by `CAPTIONS_SECRET_KEY` from the environment — **never**
  in the database. Losing the database alone gives an attacker nothing usable.
- The **user id is passed as additional authenticated data**, so a row copied
  onto another user's account fails to decrypt rather than working.
- The credential is **never returned by any endpoint**. The settings page shows
  which account it belongs to and which project, and nothing else.
- If the key is unset or malformed, storing a credential is **refused** with an
  explanation, rather than silently degrading to plaintext.
- Uploads are validated by shape first, so the commonest wrong file — an OAuth
  *client*, not a credential — is named as such instead of failing later with a
  403 from Google.

## Treating the webhook as hostile

The workflow can be POSTed to by anyone who finds the URL, so:

- **Header auth on the Webhook node.** Anonymous POSTs are rejected before any
  node runs.
- **Every sidecar URL is a hardcoded host plus a job id**, never anything from
  the webhook body. A caller-supplied URL would be an SSRF primitive *and*
  would hand the service token to whatever host the caller named.
- **The sidecar independently rejects any job id that is not 16 hex
  characters**, so the path cannot be escaped even if the id is tampered with.
- **`captions-api` binds to `127.0.0.1` only.** It is reachable from outside
  solely through nginx.

Defence in depth, deliberately: each of those four alone would be enough for
the specific attack it stops, and the id check exists precisely because "the
URL is hardcoded" is a property of a file somebody may edit later.

## Uploads

- Per-file ceiling from `MAX_UPLOAD_MB`, with nginx's `client_max_body_size` set
  at or above it.
- Files are probed with ffprobe before anything else happens; anything ffprobe
  will not open is rejected with the reason, not queued.
- Stored under a generated 16-hex id, never under the uploaded filename. The
  original name is metadata.
- Zip entries keep their accents and have Windows-illegal characters replaced —
  a zip that will not extract on the recipient's machine is a data-loss bug with
  a friendly face.

## What this does not do

Worth being explicit, because a portfolio piece that claims completeness is
worse than one that does not:

- **No 2FA, no SSO, no password-reset email.** The box has no mail server;
  resets are an admin action that hands over a starting password out of band.
- **No audit log.** Who deleted what is not recorded beyond the row being gone.
- **The login throttle is in-process memory**, so it resets on restart and would
  not be shared across replicas. Fine for one container; see
  [SCALING.md](SCALING.md).
- **No per-user rate limiting** on generation beyond the concurrency cap. The
  spend limit that matters is Google's own quota, on the user's own project.
- **No virus scanning** of uploads. They are treated as media and handed to
  ffmpeg, never executed.

## Verifying it

```bash
./test-access.sh
```

84 checks against a live server. It creates its own admin and its own member —
it needs no password of yours — makes 72 attempts to cross the isolation
boundary from every angle it can reach, asserts every one is refused, confirms
the 9 things each account *should* be able to do still work, and deletes both
accounts on the way out.
