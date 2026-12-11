"""Everything Google, using each user's own credential.

Nothing here uses a shared credential. Every call is made with what the user
uploaded — a service account key, or their own Google login via Application
Default Credentials — against the project they own, so the spend lands on their
billing. The two behave identically from here on; the only real difference is
that a user token has to name the project it is spending against. See
`auth_headers`.

The `check()` function exists because the failure modes are numerous and the raw
Google errors are unhelpful — "403 Forbidden" could be a disabled API, a missing
role, a wrong project or a dead billing account. Each of those needs a different
fix, so we work out which one it is and say so.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
VERTEX_SERVICE = "aiplatform.googleapis.com"

# Two ways to be somebody on Google, and this app takes either.
#
#   service_account  a key you downloaded for a robot you created. Bills to the
#                    project the robot lives in. Fiddly to set up: create the
#                    account, grant two roles, download a key.
#   authorized_user  Application Default Credentials — *you*, after running
#                    `gcloud auth application-default login`. No robot, no
#                    roles: whatever you can do in the console, this can do.
#
# The second is what most people actually want, and it is the reason the field
# below is keyed by type rather than being one fixed list.
REQUIRED_KEY_FIELDS = {
    "service_account": ("project_id", "private_key", "client_email"),
    "authorized_user": ("client_id", "client_secret", "refresh_token"),
}

# Tokens last an hour; keep them in memory so a batch of generations does not
# re-sign a JWT (or spend a refresh) for every request. Keyed by a digest of the
# credential itself, so re-linking a different one can never hit a stale entry.
_TOKENS: dict[str, tuple[str, float]] = {}


class GoogleError(Exception):
    """Carries a message meant to be read by a person, not a log parser."""

    def __init__(self, message: str, *, hint: str = "", status: int | None = None):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.status = status

    def as_dict(self) -> dict[str, Any]:
        return {"error": self.message, "hint": self.hint, "status": self.status}


@dataclass
class Credentials:
    key_json: str
    project_id: str
    location: str
    bucket: str
    client_email: str
    kind: str = "service_account"


# ------------------------------------------------------------------ key intake


def parse_key(raw: str) -> dict[str, Any]:
    """Validate an uploaded credential — service account key or ADC — before it
    is stored."""
    raw = (raw or "").strip()
    if not raw:
        raise GoogleError("no credentials were provided")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GoogleError(
            "that is not valid JSON",
            hint="Paste the file exactly as Google wrote it, unedited.",
        ) from exc
    if not isinstance(data, dict):
        raise GoogleError("that JSON is not a Google credential")

    kind = data.get("type")
    if kind not in REQUIRED_KEY_FIELDS:
        # The commonest wrong file by far is an OAuth *client* — the thing you
        # download from APIs & Services → Credentials. It is not a credential
        # for anybody; it is the app identity you would log in *through*.
        if "installed" in data or "web" in data:
            raise GoogleError(
                "that is an OAuth client file, not a credential",
                hint="It identifies an application, not an account, so there is "
                     "nothing to authenticate with. Run `gcloud auth "
                     "application-default login` and upload the file it writes.")
        raise GoogleError(
            f"unrecognised credential type {kind!r}",
            hint="Expected \"service_account\" (a downloaded key) or "
                 "\"authorized_user\" (what `gcloud auth application-default "
                 "login` writes).")

    missing = [f for f in REQUIRED_KEY_FIELDS[kind] if not data.get(f)]
    if missing:
        raise GoogleError(
            f"that {kind} credential is missing {', '.join(missing)}",
            hint="It looks truncated. Copy the whole file, including the braces.")
    return data


def _cache_key(key_json: str) -> str:
    return hashlib.sha256(key_json.encode()).hexdigest()


def _credentials_object(key_json: str):
    info = json.loads(key_json)
    if info.get("type") == "authorized_user":
        # Do NOT pin scopes here. A refresh token carries whatever was granted
        # at consent; asking for a narrower set does not narrow it, and asking
        # for a wider one just fails at refresh time.
        return user_credentials.Credentials.from_authorized_user_info(info)
    return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)


def _mint_token(key_json: str) -> str:
    ck = _cache_key(key_json)
    cached = _TOKENS.get(ck)
    if cached and cached[1] - 120 > time.time():
        return cached[0]
    kind = json.loads(key_json).get("type")
    creds = _credentials_object(key_json)
    try:
        creds.refresh(GoogleRequest())
    except Exception as exc:  # noqa: BLE001
        # google-auth raises a bare tuple-in-a-string here, which tells a user
        # nothing. The realistic causes each need a different fix.
        text = str(exc)
        low = text.lower()
        if kind == "authorized_user":
            if "invalid_grant" in low or "token has been expired or revoked" in low:
                raise GoogleError(
                    "that Google login has expired or been revoked",
                    hint="Run `gcloud auth application-default login` again and "
                         "upload the new file. Logins also lapse if the account's "
                         "password changed, or after ~6 months unused.") from exc
            if "deleted_client" in low or "invalid_client" in low:
                raise GoogleError(
                    "the OAuth client behind this login no longer exists",
                    hint="Re-run `gcloud auth application-default login` to get a "
                         "fresh one.") from exc
            raise GoogleError(f"could not sign in as that user: {text[:200]}",
                              hint="Re-run `gcloud auth application-default login`.") from exc
        if "account not found" in low or "invalid_grant" in low:
            raise GoogleError(
                "Google does not recognise this service account any more",
                hint="The key or the account was deleted in Cloud Console. "
                     "Create a new key and upload it again.") from exc
        if "disabled" in low:
            raise GoogleError(
                "that service account has been disabled",
                hint="Re-enable it under IAM & Admin → Service Accounts.") from exc
        raise GoogleError(f"could not sign in with the key: {text[:200]}",
                          hint="Check the key is complete and unedited.") from exc
    expiry = creds.expiry.timestamp() if creds.expiry else time.time() + 3000
    _TOKENS[ck] = (creds.token, expiry)
    return creds.token


async def token(cred: Credentials) -> str:
    """Signing a JWT is CPU work and blocks; keep it off the event loop."""
    return await asyncio.to_thread(_mint_token, cred.key_json)


def forget_token(key_json: str) -> None:
    _TOKENS.pop(_cache_key(key_json), None)


def auth_headers(cred: Credentials, access: str) -> dict[str, str]:
    """Auth header, plus the one thing user credentials cannot go without.

    A service account belongs to a project, so Google knows who to bill and
    whose quota to spend. *You* do not — a user token is valid against every
    project you can reach — so Google requires you to nominate one, and refuses
    the call with a rather opaque 403 if you have not. That is what
    `x-goog-user-project` is, and why it is only sent for the ADC case.
    """
    h = {"Authorization": f"Bearer {access}"}
    if cred.kind == "authorized_user" and cred.project_id:
        h["x-goog-user-project"] = cred.project_id
    return h


def _signin_step(cred: Credentials) -> str:
    return ("Sign in as you" if cred.kind == "authorized_user"
            else "Sign in with the key")


async def identify(key_json: str) -> tuple[str, str]:
    """Who is this credential, and of what kind? Returns (label, kind).

    A service account key states its own address. A user credential does not —
    it is only a refresh token — so we mint a token and ask Google. Worth the
    round trip: "linked as you@…" is the whole difference between trusting
    the settings page and guessing at it.
    """
    info = json.loads(key_json)
    kind = info.get("type", "service_account")
    if kind == "service_account":
        return info.get("client_email", ""), kind

    access = await asyncio.to_thread(_mint_token, key_json)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get("https://www.googleapis.com/oauth2/v3/userinfo",
                                 headers={"Authorization": f"Bearer {access}"})
        if r.status_code == 200:
            who = r.json()
            label = who.get("email") or who.get("sub") or ""
            if label:
                return label, kind
    except Exception:  # noqa: BLE001 — a name is a nicety, not a requirement
        pass
    # The login works; we just cannot put a face to it. Still linkable.
    return "your Google account", kind


# ------------------------------------------------------------------- diagnosis


def _explain(resp: httpx.Response, what: str, kind: str = "service_account") -> GoogleError:
    """Turn a Google error body into something worth reading."""
    reason = ""
    try:
        body = resp.json().get("error", {})
        detail = body.get("message", "")
        status = body.get("status", "")
        # The message is often generic while `details[].reason` is exact. This
        # is the difference between "Invalid resource field value in the
        # request" and knowing the project is not entitled to the API.
        for item in body.get("details") or []:
            if item.get("reason"):
                reason = item["reason"]
                break
    except Exception:  # noqa: BLE001
        detail, status = resp.text[:300], ""

    low = f"{detail} {status}".lower()
    user = kind == "authorized_user"
    if reason == "RESOURCE_PROJECT_INVALID":
        # Reads like "your project has no access" and very often is not. Posting
        # to `interactions:create` — a method that does not exist on this API —
        # produced exactly this, for every model, in every region, which sent a
        # day of debugging after an allowlist that was never needed. Check the
        # URL before believing the project is at fault.
        return GoogleError(
            f"{what}: the project was refused by that API",
            hint="RESOURCE_PROJECT_INVALID. It means the project id in the URL "
                 "was not accepted — which a wrong endpoint or region produces "
                 "just as readily as a project genuinely lacking access. Confirm "
                 "the path and location are right before asking Google for access.",
            status=resp.status_code)
    if resp.status_code in (401, 403) and "quota project" in low:
        # The signature failure of user credentials, and the message Google
        # gives is famously unhelpful about how to fix it.
        hint = ("This login has no project attached to bill the call to. Run "
                "`gcloud auth application-default set-quota-project YOUR_PROJECT` "
                "and upload the file again, or check the project id above is one "
                "you can actually use.")
    elif resp.status_code == 403 and "billing" in low:
        hint = "The project has no active billing account. Attach one in Cloud Console → Billing."
    elif resp.status_code == 403 and ("permission" in low or "denied" in low):
        hint = ("Your Google account cannot do this in that project. Check you "
                "picked the right project id." if user else
                "The service account is missing a role. It needs roles/aiplatform.user "
                "on the project, and object admin on the bucket.")
    elif resp.status_code == 403 and ("disabled" in low or "not been used" in low):
        hint = "Enable the Vertex AI API on the project, then try again."
    elif resp.status_code == 404:
        hint = "Check the project id, the region, and that the model is available there."
    elif resp.status_code == 429:
        hint = ("You are over your Vertex quota for this model. Request more in "
                "Cloud Console → IAM & Admin → Quotas, or generate fewer at once.")
    elif resp.status_code >= 500:
        hint = "Google-side error. Usually worth retrying."
    else:
        hint = ""
    return GoogleError(f"{what}: {detail or resp.text[:200]}", hint=hint,
                       status=resp.status_code)


async def check(cred: Credentials) -> dict[str, Any]:
    """Work out whether this account can actually generate, and if not, why."""
    steps: list[dict[str, Any]] = []

    def note(name: str, ok: bool, detail: str = "", hint: str = "",
             link: str = "", link_label: str = "", action: str = "") -> None:
        steps.append({"step": name, "ok": ok, "detail": detail, "hint": hint,
                      "link": link, "link_label": link_label, "action": action})

    console = (f"https://console.cloud.google.com/apis/library/{VERTEX_SERVICE}"
               f"?project={cred.project_id}")

    try:
        access = await token(cred)
    except Exception as exc:  # noqa: BLE001
        note(_signin_step(cred), False, str(exc)[:300],
             "The credential may have been revoked or deleted.")
        return {"ok": False, "steps": steps}
    note(_signin_step(cred), True, cred.client_email)

    headers = auth_headers(cred, access)
    async with httpx.AsyncClient(timeout=30, headers=headers) as client:
        # 1. Is Vertex AI switched on for this project?
        try:
            r = await client.get(
                f"https://serviceusage.googleapis.com/v1/projects/{cred.project_id}"
                f"/services/{VERTEX_SERVICE}")
            if r.status_code == 200:
                state = r.json().get("state")
                ok = state == "ENABLED"
                note("Vertex AI API enabled", ok, state or "",
                     "" if ok else "Switch it on in Cloud Console, or let this page try. "
                                   f"By hand: gcloud services enable {VERTEX_SERVICE} "
                                   f"--project {cred.project_id}",
                     link="" if ok else console,
                     link_label="" if ok else "Open in Cloud Console",
                     action="" if ok else "enable-vertex")
            else:
                err = _explain(r, "could not read the API state", cred.kind)
                # Reading service state needs its own permission; not being able
                # to check is not the same as it being off, so do not fail here.
                note("Vertex AI API enabled", True,
                     "could not verify — will find out on first use", err.hint,
                     link=console, link_label="Check in Cloud Console")
        except Exception as exc:  # noqa: BLE001
            note("Vertex AI API enabled", True, f"could not verify ({exc})", "",
                 link=console, link_label="Check in Cloud Console")

        # 2. Does the output bucket exist, and can we write to it?
        if not cred.bucket:
            # Not a failure any more. Everything works without one; a bucket only
            # changes *how* a finished video comes back.
            note("Output bucket", True, "none — videos come back inline instead",
                 "Optional. Add one only if very large clips ever fail to arrive.")
        else:
            r = await client.get(
                f"https://storage.googleapis.com/storage/v1/b/{cred.bucket}")
            if r.status_code == 200:
                loc = r.json().get("location", "")
                note("Output bucket exists", True, f"{cred.bucket} ({loc})")
                probe = f"captions-probe-{int(time.time())}.txt"
                w = await client.post(
                    f"https://storage.googleapis.com/upload/storage/v1/b/{cred.bucket}/o",
                    params={"uploadType": "media", "name": probe},
                    content=b"ok", headers={**headers, "Content-Type": "text/plain"})
                if w.status_code in (200, 201):
                    note("Bucket is writable", True, "")
                    await client.delete(
                        f"https://storage.googleapis.com/storage/v1/b/{cred.bucket}/o/{probe}")
                else:
                    e = _explain(w, "cannot write to the bucket", cred.kind)
                    note("Bucket is writable", False, e.message, e.hint
                         or "Grant the service account roles/storage.objectAdmin on this bucket.")
            elif r.status_code == 404:
                note("Output bucket exists", False, f"{cred.bucket} not found",
                     "Create it in Cloud Storage, in the same project.")
            else:
                e = _explain(r, "cannot read the bucket", cred.kind)
                note("Output bucket exists", False, e.message, e.hint)

        # 3. Can this account reach the Interactions API? Veo does not use it, so
        # everything above can pass while Gemini models are refused outright —
        # which is exactly what happened here, and it cost a 13-clip batch to
        # find out. Asked with a deliberately empty body: whatever comes back,
        # nothing is generated and nothing is billed. Any 400 other than
        # RESOURCE_PROJECT_INVALID means the project is accepted and the
        # complaint is about the empty body, which is the answer we want.
        try:
            # An empty body: refused with "Provide a 'model'…", which is all we
            # need. Anything that would be *accepted* here starts a real,
            # billable video, so this must stay something Google will reject.
            r = await client.post(f"{_interactions_base(cred, 'global')}/interactions",
                                  json={})
            reason = ""
            try:
                for item in (r.json().get("error") or {}).get("details") or []:
                    if item.get("reason"):
                        reason = item["reason"]
                        break
            except Exception:  # noqa: BLE001
                pass
            if reason == "RESOURCE_PROJECT_INVALID":
                note("Gemini models (Interactions API)", False,
                     f"{cred.project_id} is refused (RESOURCE_PROJECT_INVALID)",
                     "Veo still works — this only blocks Gemini models such as "
                     "Omni Flash. Check the project id and region first: this same "
                     "error is what a wrong endpoint produces, not only a project "
                     "that lacks access.")
            elif r.status_code in (401, 403):
                e = _explain(r, "cannot reach the Interactions API", cred.kind)
                note("Gemini models (Interactions API)", False, e.message, e.hint)
            else:
                note("Gemini models (Interactions API)", True, "reachable")
        except Exception as exc:  # noqa: BLE001 — a probe that cannot run is not
            note("Gemini models (Interactions API)", True,   # a reason to fail
                 f"could not verify ({exc})", "")

    return {"ok": all(s["ok"] for s in steps), "steps": steps}


async def enable_vertex(cred: Credentials) -> dict[str, Any]:
    """Switch the Vertex AI API on for their project, if the key is allowed to.

    Needs `serviceusage.services.enable`, which the two roles we recommend do
    NOT include — on purpose, since it is a broader permission than generating
    video requires. So this is a convenience that may well fail, and when it
    does we hand back the console link and the gcloud command instead.
    """
    access = await token(cred)
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            f"https://serviceusage.googleapis.com/v1/projects/{cred.project_id}"
            f"/services/{VERTEX_SERVICE}:enable",
            headers={**auth_headers(cred, access),
                     "Content-Type": "application/json"}, json={})
    if r.status_code >= 300:
        err = _explain(r, "could not enable it from here", cred.kind)
        raise GoogleError(
            err.message,
            hint="Your service account is not allowed to enable APIs, which is "
                 "normal — the roles we recommend deliberately do not include it. "
                 f"Enable it yourself: gcloud services enable {VERTEX_SERVICE} "
                 f"--project {cred.project_id}",
            status=r.status_code)
    return {"ok": True}


# ------------------------------------------------------------------ generation


def _endpoint(cred: Credentials, model: str, verb: str,
              location: str | None = None) -> str:
    """`location` overrides the credential's region for a model not served there.

    `global` is not a region prefix — its host is the bare one. Getting this
    wrong is a 404 that reads exactly like a wrong model id, so it is worth the
    branch: Omni Flash lives at global and Veo 404s there, verified against a
    live project on 2026-08-16.
    """
    loc = location or cred.location
    host = "aiplatform.googleapis.com" if loc == "global" \
        else f"{loc}-aiplatform.googleapis.com"
    return (f"https://{host}/v1/projects/{cred.project_id}/locations/{loc}"
            f"/publishers/google/models/{model}:{verb}")


async def submit(cred: Credentials, *, model: str, prompt: str,
                 duration: int, aspect_ratio: str, resolution: str,
                 generate_audio: bool, negative_prompt: str = "",
                 image_bytes: bytes | None = None, image_mime: str = "image/jpeg",
                 person_generation: str = "allow_adult",
                 seed: int | None = None, output_prefix: str = "") -> str:
    """Start a generation. Returns the long-running operation name."""
    import base64 as _b64

    instance: dict[str, Any] = {"prompt": prompt}
    if negative_prompt:
        instance["negativePrompt"] = negative_prompt
    if image_bytes:
        instance["image"] = {"bytesBase64Encoded": _b64.b64encode(image_bytes).decode(),
                             "mimeType": image_mime}

    parameters: dict[str, Any] = {
        "sampleCount": 1,
        "durationSeconds": duration,
        "aspectRatio": aspect_ratio,
        "resolution": resolution,
        "generateAudio": generate_audio,
        "personGeneration": person_generation,
    }
    # A bucket is optional. With one, Veo writes the file there and we fetch and
    # delete it; without one it hands the video back inline as base64. The second
    # is worse for very large clips but removes an entire setup step — no bucket
    # to create, no storage role to grant — which is the difference between a
    # colleague getting started in two minutes and not getting started.
    if cred.bucket:
        parameters["storageUri"] = f"gs://{cred.bucket}/{output_prefix}"

    if seed is not None:
        parameters["seed"] = seed

    access = await token(cred)
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            _endpoint(cred, model, "predictLongRunning"),
            headers={**auth_headers(cred, access),
                     "Content-Type": "application/json"},
            json={"instances": [instance], "parameters": parameters})
    if r.status_code >= 300:
        raise _explain(r, "Veo refused the request", cred.kind)
    name = r.json().get("name")
    if not name:
        raise GoogleError("Veo accepted the request but returned no operation name")
    return name


async def poll(cred: Credentials, model: str, operation_name: str) -> dict[str, Any]:
    """Returns {done, gcs_uri?, error?}. Veo can take minutes."""
    access = await token(cred)
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            _endpoint(cred, model, "fetchPredictOperation"),
            headers={**auth_headers(cred, access),
                     "Content-Type": "application/json"},
            json={"operationName": operation_name})
    if r.status_code >= 300:
        raise _explain(r, "could not check on the generation", cred.kind)

    body = r.json()
    if not body.get("done"):
        return {"done": False}
    if "error" in body:
        err = body["error"]
        raise GoogleError(f"Veo failed: {err.get('message', err)}",
                          hint="Safety filters reject some prompts outright. "
                               "Try rewording, or a different reference image.")

    resp = body.get("response") or {}
    videos = (resp.get("videos") or resp.get("generatedSamples")
              or resp.get("predictions") or [])
    for v in videos:
        uri = (v.get("gcsUri") or v.get("uri")
               or (v.get("video") or {}).get("uri"))
        if uri:
            return {"done": True, "gcs_uri": uri}
        # No bucket was given, so the bytes came back with the operation.
        b64 = (v.get("bytesBase64Encoded")
               or (v.get("video") or {}).get("bytesBase64Encoded"))
        if b64:
            import base64 as _b64
            return {"done": True, "data": _b64.b64decode(b64)}

    # Some responses carry a filter reason instead of a video.
    reason = resp.get("raiMediaFilteredReasons") or resp.get("raiFilteredReason")
    if reason:
        raise GoogleError(f"Veo filtered the result: {reason}",
                          hint="Reword the prompt, or turn off person generation.")
    raise GoogleError("Veo finished but returned no video",
                      hint=f"Raw response: {json.dumps(resp)[:300]}")


# ---------------------------------------------------- the Interactions API
#
# Gemini Omni Flash is not reachable through `generateContent`. Asking it
# directly says so, in as many words:
#
#     gemini-omni-flash-preview is only supported in the Interactions API
#     and cannot be called directly via generateContent.
#
# So it runs on `v1beta1/.../interactions`, which is a different shape again
# from Veo — but happily still long-running, so it fits the same submit-then-poll
# rhythm the rest of this module already has:
#
#     POST v1beta1/projects/{p}/locations/{loc}/interactions       -> an id
#     GET  v1beta1/projects/{p}/locations/{loc}/interactions/{id}  -> status
#
# Note the plain `/interactions`, not `interactions:create`. The v1beta1
# discovery document advertises a `CreateInteraction` method at
# `interactions:create` taking a nested `{"interaction": {...}}` envelope — and
# that path answers 400 RESOURCE_PROJECT_INVALID for every model in every
# region, which reads exactly like a project with no access and is not. The
# endpoint that works is the flat one below. Discovery was wrong; the API won.
#
# The body is flat — `model`, `input`, `response_format`, `generation_config` —
# and is the same shape the Gemini Developer API documents, not the protobuf
# envelope in the discovery document. Confirmed against a live project on
# 2026-08-16: it returns 200 with an id, and the finished video lands in the
# bucket named by `gcs_uri`.
#
# Values are lowercase strings throughout (`text_to_video`, `9:16`, `uri`), not
# the SCREAMING_ENUM constants the protos use. Ask for a bad one and the API
# lists the valid set, which is the cheapest documentation there is:
#
#   task  -> text_to_video, image_to_video, reference_to_video, edit, extend
#   type  -> text, image, audio, …
#
# An image input is {"type": "image", "mime_type": …, "data": <base64>} — `uri`
# works too, but a bad one is accepted and fails later, having started a
# billable generation. Probe this API with bodies you are certain it refuses.

VIDEO_TASKS = {"text": "text_to_video", "image": "image_to_video"}

# Confirmed by the API itself, which lists them when given a bad one:
#   text_to_video, image_to_video, reference_to_video, edit, extend
ASPECT_RATIOS = ("9:16", "16:9")

INTERACTION_DONE = {"completed"}
INTERACTION_BAD = {"failed", "cancelled", "expired"}


def _interactions_base(cred: Credentials, location: str | None = None) -> str:
    loc = location or cred.location
    host = "aiplatform.googleapis.com" if loc == "global" \
        else f"{loc}-aiplatform.googleapis.com"
    return f"https://{host}/v1beta1/projects/{cred.project_id}/locations/{loc}"


async def interaction_create(cred: Credentials, *, model: str, prompt: str,
                             duration: int = 8, aspect_ratio: str = "9:16",
                             image_bytes: bytes | None = None,
                             image_mime: str = "image/jpeg",
                             location: str | None = None,
                             output_prefix: str = "") -> str:
    """Start a generation. Returns the interaction id to poll."""
    import base64 as _b64

    if aspect_ratio not in ASPECT_RATIOS:
        raise GoogleError(f"{model} cannot do {aspect_ratio}",
                          hint=f"It supports {' and '.join(ASPECT_RATIOS)}.")

    # An image turns this into image_to_video; the model is told so explicitly
    # rather than left to infer it from the presence of an attachment.
    items: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if image_bytes:
        items.append({"type": "image", "mime_type": image_mime,
                      "data": _b64.b64encode(image_bytes).decode()})

    body = {
        "model": model,
        "input": items,
        "response_format": [{
            "type": "video",
            # Straight into the bucket the account is already linked to, which
            # reuses the download-and-then-delete path Veo has always used.
            "delivery": "uri",
            "gcs_uri": f"gs://{cred.bucket}/{output_prefix}",
            "aspect_ratio": aspect_ratio,
            "duration": f"{int(duration)}s",
        }],
        "generation_config": {
            "video_config": {"task": VIDEO_TASKS["image" if image_bytes else "text"]},
        },
        # Returns an id straight away instead of holding a connection open for
        # the minutes the video takes.
        "background": True,
    }

    access = await token(cred)
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            f"{_interactions_base(cred, location)}/interactions",
            headers={**auth_headers(cred, access), "Content-Type": "application/json"},
            json=body)
    if r.status_code >= 300:
        raise _explain(r, "the model refused the request", cred.kind)

    payload = r.json()
    ident = payload.get("id")
    if not ident:
        raise GoogleError("the model accepted the request but returned no id",
                          hint=f"Raw response: {json.dumps(payload)[:300]}")
    return ident


def _video_from_steps(steps: list[dict[str, Any]]) -> tuple[bytes | None, str | None]:
    """Find the video on a finished interaction.

    It arrives as a `model_output` step whose content carries
    `{"type": "video", "uri": "gs://…", "mime_type": "video/mp4"}`. The other
    steps are the echoed input and the model's own thinking, and neither is
    something to go looking for a video in.
    """
    import base64 as _b64

    for step in steps or []:
        for content in step.get("content") or []:
            if content.get("type") != "video":
                continue
            if content.get("data"):
                return _b64.b64decode(content["data"]), None
            if content.get("uri"):
                return None, content["uri"]
    return None, None


async def interaction_poll(cred: Credentials, interaction_id: str,
                           location: str | None = None) -> dict[str, Any]:
    """Returns {done: False} or {done: True, data|uri}. Raises on failure."""
    access = await token(cred)
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(
            f"{_interactions_base(cred, location)}/interactions/{interaction_id}",
            headers=auth_headers(cred, access))
    if r.status_code >= 300:
        raise _explain(r, "could not check on the generation", cred.kind)

    body = r.json()
    status = (body.get("status") or "").lower()
    if status in INTERACTION_BAD:
        errors = body.get("errors") or []
        why = "; ".join(e.get("message", "") for e in errors if e.get("message"))
        raise GoogleError(f"the model reported {status}" + (f": {why}" if why else ""),
                          hint="Safety filters reject some prompts outright. "
                               "Try rewording, or a different reference image.")
    if status not in INTERACTION_DONE:
        return {"done": False}

    data, uri = _video_from_steps(body.get("steps") or [])
    if data is None and uri is None:
        raise GoogleError("the model finished but returned no video",
                          hint=f"Raw response: {json.dumps(body)[:300]}")
    return {"done": True, "data": data, "uri": uri}


async def fetch_file(cred: Credentials, file_uri: str, dest) -> int:
    """Download a video the model handed back as a URI rather than inline."""
    access = await token(cred)
    headers = auth_headers(cred, access)
    size = 0
    async with httpx.AsyncClient(timeout=600, headers=headers,
                                 follow_redirects=True) as client:
        async with client.stream("GET", file_uri) as r:
            if r.status_code >= 300:
                await r.aread()
                raise _explain(r, "could not download the generated video", cred.kind)
            with open(dest, "wb") as fh:
                async for chunk in r.aiter_bytes(1 << 20):
                    fh.write(chunk)
                    size += len(chunk)
    return size


async def fetch_output(cred: Credentials, gcs_uri: str, dest) -> int:
    """Download the finished mp4, then delete it from their bucket — we keep the
    copy, and leaving it costs them storage."""
    from urllib.parse import quote

    if not gcs_uri.startswith("gs://"):
        raise GoogleError(f"unexpected output location {gcs_uri!r}")
    bucket, _, obj = gcs_uri[5:].partition("/")
    access = await token(cred)
    headers = auth_headers(cred, access)
    size = 0

    async with httpx.AsyncClient(timeout=300, headers=headers) as client:
        url = (f"https://storage.googleapis.com/storage/v1/b/{bucket}"
               f"/o/{quote(obj, safe='')}?alt=media")
        async with client.stream("GET", url) as r:
            if r.status_code >= 300:
                await r.aread()
                raise _explain(r, "could not download the generated video", cred.kind)
            with open(dest, "wb") as fh:
                async for chunk in r.aiter_bytes(1 << 20):
                    fh.write(chunk)
                    size += len(chunk)
        try:
            await client.delete(f"https://storage.googleapis.com/storage/v1/b/{bucket}"
                                f"/o/{quote(obj, safe='')}")
        except Exception:  # noqa: BLE001 — the copy is safe; tidying is best effort
            pass
    return size


# ------------------------------------------------------------ image models
#
# Nano Banana and friends. A third shape again, and mercifully the simplest:
# plain `generateContent`, one call, the image inline in the response.
#
#   * NOT the Interactions API. That surface answers "Unsupported model
#     interaction: gemini-3.1-flash-image" the moment an image is among the
#     inputs — which is exactly the case that matters, since editing an existing
#     picture is the main use.
#   * `thinkingConfig.thinkingLevel`, not `thinkingLevel`. The latter is not a
#     field on this GenerationConfig at all, on v1 or v1beta1.
#   * `imageConfig.imageOutputOptions.mimeType` carries the format; the size and
#     shape sit one level up on `imageConfig`.
#   * No bucket anywhere: images come back as inline base64, so this path works
#     for an account that has never configured Cloud Storage.
#
# Valid values, as the API itself reports them when given a bad one:
#   aspectRatio  1:1 2:3 3:2 3:4 4:3 4:5 5:4 9:16 16:9 21:9
#   imageSize    512 1K 2K 4K
#   thinkingLevel MINIMAL LOW MEDIUM HIGH

IMAGE_SIZES = ("512", "1K", "2K", "4K")
IMAGE_ASPECTS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
THINKING_LEVELS = ("MINIMAL", "LOW", "MEDIUM", "HIGH")


async def generate_image(cred: Credentials, *, model: str, prompt: str,
                         source_bytes: bytes | None = None,
                         source_mime: str = "image/jpeg",
                         aspect_ratio: str = "9:16", image_size: str = "1K",
                         mime_type: str = "image/jpeg", quality: int = 90,
                         thinking_level: str = "MINIMAL",
                         location: str | None = None,
                         timeout: float = 300.0) -> tuple[bytes, str]:
    """Generate or edit one image. Returns (bytes, mime).

    With `source_bytes` this is an edit — the picture goes in alongside the
    instruction and the model returns a new one.
    """
    if aspect_ratio not in IMAGE_ASPECTS:
        raise GoogleError(f"{aspect_ratio} is not a shape this model makes",
                          hint=f"Pick one of {', '.join(IMAGE_ASPECTS)}.")
    if image_size not in IMAGE_SIZES:
        raise GoogleError(f"{image_size} is not a size this model makes",
                          hint=f"Pick one of {', '.join(IMAGE_SIZES)}.")

    import base64 as _b64

    parts: list[dict[str, Any]] = [{"text": prompt}]
    if source_bytes:
        parts.append({"inlineData": {"mimeType": source_mime,
                                     "data": _b64.b64encode(source_bytes).decode()}})

    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {
                "aspectRatio": aspect_ratio,
                "imageSize": image_size,
                "imageOutputOptions": {"mimeType": mime_type,
                                       "compressionQuality": int(quality)},
                "personGeneration": "ALLOW_ADULT",
            },
            "thinkingConfig": {"thinkingLevel": thinking_level},
        },
    }

    access = await token(cred)
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(
            _endpoint(cred, model, "generateContent", location),
            headers={**auth_headers(cred, access), "Content-Type": "application/json"},
            json=body)
    if r.status_code >= 300:
        raise _explain(r, "the model refused the request", cred.kind)

    payload = r.json()
    candidates = payload.get("candidates") or []
    if not candidates:
        blocked = (payload.get("promptFeedback") or {}).get("blockReason")
        raise GoogleError(f"the prompt was blocked: {blocked}" if blocked
                          else "the model returned nothing",
                          hint="Reword it, or use a different source picture.")

    first = candidates[0]
    for part in (first.get("content") or {}).get("parts") or []:
        inline = part.get("inlineData") or part.get("inline_data") or {}
        data = inline.get("data")
        if data:
            return _b64.b64decode(data), (inline.get("mimeType")
                                          or inline.get("mime_type") or mime_type)

    reason = first.get("finishReason") or ""
    if reason and reason not in ("STOP", "FINISH_REASON_UNSPECIFIED"):
        raise GoogleError(f"the model stopped early: {reason}",
                          hint="Safety filters reject some prompts and some "
                               "source pictures outright. Try rewording.")
    raise GoogleError("the model finished but returned no image",
                      hint=f"Raw response: {json.dumps(payload)[:300]}")


# ------------------------------------------------------------- understanding
#
# A model that watches a video and answers in JSON — the long reels' AI editor
# (editor_ai.py). Same generateContent surface as images above, with the answer
# constrained by `responseSchema`, so what comes back parses or the call failed.
# Thought summaries, if any, are parts marked `thought` and are skipped.


async def generate_json(cred: Credentials, *, model: str, body: dict[str, Any],
                        location: str | None = None,
                        timeout: float = 300.0) -> tuple[Any, dict[str, Any]]:
    """POST a generateContent body; return (parsed JSON answer, usageMetadata)."""
    access = await token(cred)
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(
            _endpoint(cred, model, "generateContent", location),
            headers={**auth_headers(cred, access), "Content-Type": "application/json"},
            json=body)
    if r.status_code >= 300:
        raise _explain(r, "the model refused the request", cred.kind)

    payload = r.json()
    usage = payload.get("usageMetadata") or {}
    candidates = payload.get("candidates") or []
    if not candidates:
        blocked = (payload.get("promptFeedback") or {}).get("blockReason")
        raise GoogleError(f"the request was blocked: {blocked}" if blocked
                          else "the model returned nothing")
    first = candidates[0]
    text = "".join(part.get("text", "")
                   for part in (first.get("content") or {}).get("parts") or []
                   if not part.get("thought"))
    reason = first.get("finishReason") or ""
    if not text.strip():
        raise GoogleError(f"the model returned no answer ({reason or 'no reason given'})")
    try:
        return json.loads(text), usage
    except ValueError:
        raise GoogleError(f"the model's answer was not valid JSON ({reason})",
                          hint=f"It began: {text[:200]}")
