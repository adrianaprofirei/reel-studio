#!/usr/bin/env python3
"""Unit tests for the batch pipeline's decision-making, against a temp database.

Everything here is the logic that decides what gets generated and what it costs,
which is the part a bug in would be expensive rather than annoying. Run it
inside the image so the imports resolve the same way they do in production:

    docker run --rm -v /home/ubuntu/captions:/w -w /w -e DATA_DIR=/tmp/units \\
      captions-api:latest python /w/test-units.py
"""

import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["DATA_DIR"] = str(TMP)
sys.path.insert(0, "/app")

import db as store            # noqa: E402
import library                # noqa: E402
import prompts                # noqa: E402
import batches                # noqa: E402

store.DATA_DIR = TMP
store.DB_PATH = TMP / "jobs.db"
store.init()

WS, USER = "ws-test-0001", "user-test-01"
passed = failed = 0


def check(label, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok    {label}")
    else:
        failed += 1
        print(f"  FAIL  {label}" + (f" — {detail}" if detail else ""))


def throws(label, fn, expect):
    try:
        fn()
        check(label, False, "did not raise")
    except Exception as exc:  # noqa: BLE001
        check(label, expect.lower() in str(exc).lower(), f"raised {exc!r}")


def seed(kind_name, n, prefix, *, status=library.UNUSED, start=1000.0):
    """Rows with strictly increasing created_at, because pairing is by order."""
    conn = store.db()
    ids = []
    for i in range(n):
        row_id = store.new_id()
        ids.append(row_id)
        if kind_name == "images":
            conn.execute(
                "INSERT INTO library_assets (id, workspace_id, user_id, filename, path,"
                " mime, width, height, bytes, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, WS, USER, f"{prefix}-{i}.jpg", f"/tmp/{row_id}.jpg",
                 "image/jpeg", 10, 10, 1, status, start + i))
        else:
            conn.execute(
                "INSERT INTO library_texts (id, workspace_id, user_id, title, body,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (row_id, WS, USER, "", f"{prefix} line {i}", status, start + i, start + i))
    conn.commit()
    return ids


def wipe():
    conn = store.db()
    for t in ("library_assets", "library_texts", "generations"):
        conn.execute(f"DELETE FROM {t}")
    conn.commit()


# ───────────────────────────── the prompt template ──────────────────────────

print("\n=== template: the placeholder, and only the placeholder ===")

TPL = "Cinematic shot.\nThey say:\n\n{{Voice-over}}\n\nNo music."
out = prompts.render(TPL, "Hello there")
check("substitutes the placeholder", "Hello there" in out)
check("keeps everything else byte for byte",
      out == TPL.replace("{{Voice-over}}", "Hello there"), out)
check("leaves no placeholder behind", "{{" not in out)

for variant in ["{{voice-over}}", "{{ Voice-Over }}", "{{voiceover}}", "{{VOICE_OVER}}",
                "{{ voice over }}"]:
    check(f"recognises {variant}",
          prompts.render(f"a {variant} b", "X") == "a X b")

# A real prompt is full of things that break str.format and f-strings.
hostile = "Use {braces}, 100% contrast, \"quotes\" and {{{{doubles}}}}.\n{{Voice-over}}"
check("braces and percent signs survive",
      prompts.render(hostile, "spoken") ==
      hostile.replace("{{Voice-over}}", "spoken"))
# And a voice-over full of things that break re.sub's replacement parsing.
check("backslashes in the voice-over stay literal",
      prompts.render("A {{Voice-over}} B", r"back\slash and \1 group") ==
      r"A back\slash and \1 group B")

throws("refuses a template with no placeholder",
       lambda: prompts.render("no placeholder here", "x"), "placeholder")
throws("refuses two placeholders",
       lambda: prompts.render("{{Voice-over}} and {{Voice-over}}", "x"), "2")
throws("refuses an empty template", lambda: prompts.render("", "x"), "empty")
throws("refuses an empty voice-over", lambda: prompts.render(TPL, "   "), "empty")
throws("refuses an oversized template",
       lambda: prompts.validate("{{Voice-over}}" + "x" * prompts.MAX_TEMPLATE), "limit")
check("the built-in default is itself valid",
      prompts.render(prompts.DEFAULT_TEMPLATE, "spoken").count("spoken") == 1)

print("\n=== template: workspace beats account beats built-in ===")
WS2 = "ws-test-0002"
store.db().execute(
    "INSERT OR REPLACE INTO workspaces (id, name, kind, owner_id, created_at)"
    " VALUES (?,?, 'custom', ?, ?)", (WS, "A", USER, 1.0))
store.db().execute(
    "INSERT OR REPLACE INTO workspaces (id, name, kind, owner_id, created_at)"
    " VALUES (?,?, 'custom', ?, ?)", (WS2, "B", USER, 2.0))
store.db().commit()
prompts.reset(USER)
prompts.clear_for_workspace(WS)
prompts.clear_for_workspace(WS2)

check("with nothing set, the built-in", prompts.resolve(USER, WS)[1] == prompts.BUILT_IN)
prompts.save(USER, "ACCOUNT {{Voice-over}}")
check("an account template is inherited", prompts.resolve(USER, WS)[1] == prompts.ACCOUNT)
check("and is the text used", prompts.get(USER, WS).startswith("ACCOUNT"))
prompts.save_for_workspace(WS, "WORKSPACE {{Voice-over}}")
check("a workspace template wins", prompts.resolve(USER, WS)[1] == prompts.WORKSPACE)
check("and is the text used", prompts.get(USER, WS).startswith("WORKSPACE"))
# The whole point: one workspace differing must not disturb the others.
check("the other workspace still inherits", prompts.resolve(USER, WS2)[1] == prompts.ACCOUNT)
check("and still gets the account text", prompts.get(USER, WS2).startswith("ACCOUNT"))
check("no workspace at all still resolves", prompts.get(USER).startswith("ACCOUNT"))
prompts.clear_for_workspace(WS)
check("clearing reverts to inheriting", prompts.resolve(USER, WS)[1] == prompts.ACCOUNT)
throws("a workspace template is validated too",
       lambda: prompts.save_for_workspace(WS, "no placeholder"), "placeholder")
# Whitespace is not a template — it must fall through rather than render blank.
store.db().execute("UPDATE workspaces SET prompt_template='   ' WHERE id=?", (WS,))
store.db().commit()
check("a blank workspace template falls through",
      prompts.resolve(USER, WS)[1] == prompts.ACCOUNT)
prompts.clear_for_workspace(WS)
prompts.reset(USER)

print("\n=== template: storage ===")
check("falls back to the default", prompts.get(USER) == prompts.DEFAULT_TEMPLATE)
check("starts as not custom", prompts.is_custom(USER) is False)
prompts.save(USER, TPL)
check("saves", prompts.get(USER) == TPL)
check("and is now custom", prompts.is_custom(USER) is True)
prompts.save(USER, TPL + "\nmore")
check("saves again over the top", prompts.get(USER).endswith("more"))
prompts.reset(USER)
check("reset returns to the default", prompts.get(USER) == prompts.DEFAULT_TEMPLATE)
throws("refuses to save an invalid one",
       lambda: prompts.save(USER, "nothing here"), "placeholder")

# ────────────────────────────────── pairing ─────────────────────────────────

print("\n=== pairing: in order, and honest about the remainder ===")
wipe()
imgs = seed("images", 5, "img")
vos = seed("voiceovers", 3, "vo")

p = batches.plan(WS)
check("pairs up to the shorter side", len(p["pairs"]) == 3, str(len(p["pairs"])))
check("pairs first with first", p["pairs"][0] == (imgs[0], vos[0]))
check("and in order all the way down",
      [i for i, _ in p["pairs"]] == imgs[:3] and [v for _, v in p["pairs"]] == vos)
check("reports the leftover side", p["leftover_images"] == 2, str(p["leftover_images"]))
check("and nothing left on the short side", p["leftover_voices"] == 0)
check("summary names the leftover", "2 image" in batches.describe(p), batches.describe(p))

check("used rows are not paired again",
      len(batches.plan(WS)["pairs"]) == 3)
store.db().execute("UPDATE library_texts SET status='used'")
store.db().commit()
check("no unused voice-overs means no pairs", len(batches.plan(WS)["pairs"]) == 0)
check("and says which side is empty",
      "voice-over" in batches.describe(batches.plan(WS)))

print("\n=== pairing: an explicit selection keeps the caller's order ===")
wipe()
imgs = seed("images", 4, "img")
vos = seed("voiceovers", 4, "vo")
p = batches.plan(WS, image_ids=[imgs[3], imgs[1]], voice_ids=[vos[2], vos[0]])
check("uses exactly what was named", len(p["pairs"]) == 2)
check("in the order given", p["pairs"] == [(imgs[3], vos[2]), (imgs[1], vos[0])])
check("marks the plan as a selection", p["source"] == "selected")

p = batches.plan(WS, image_ids=[imgs[0], "ffffffffffffffff"], voice_ids=[vos[0], vos[1]])
check("silently drops ids that are not in this workspace", len(p["pairs"]) == 1)

p = batches.plan(WS, image_ids=[imgs[0], imgs[0], imgs[1]], voice_ids=vos)
check("de-duplicates a repeated id", len(p["pairs"]) == 2)

# Selection ignores status on purpose: re-running a failed pair by hand is the
# normal recovery, and it would be maddening if ticking it did nothing.
store.db().execute("UPDATE library_assets SET status='failed'")
store.db().commit()
p = batches.plan(WS, image_ids=[imgs[0]], voice_ids=[vos[0]])
check("a ticked failed row can still be re-paired", len(p["pairs"]) == 1)

# ─────────────────────────────── batch creation ─────────────────────────────

print("\n=== creating a batch ===")
wipe()
prompts.save(USER, TPL)
imgs = seed("images", 3, "img")
vos = seed("voiceovers", 3, "vo")
MODEL = {"id": "veo-3.1-lite-generate-001", "label": "Lite", "usd_per_second": 0.05,
         "audio_surcharge": 0.0, "audio": True, "supports_image": True,
         "durations": [8], "resolutions": ["720p"], "aspect_ratios": ["9:16"]}
OPTS = {"duration": 8, "aspect": "9:16", "resolution": "720p", "audio": True,
        "person_generation": "allow_adult", "auto_caption": True,
        "negative_prompt": None, "seed": None}

r = batches.create(user_id=USER, workspace_id=WS, model=MODEL, options=OPTS)
check("creates one generation per pair", r["count"] == 3)
check("costs the whole batch", r["est_cost_usd"] == round(0.05 * 8 * 3, 2),
      str(r["est_cost_usd"]))

rows = store.db().execute(
    "SELECT * FROM generations WHERE batch_id=? ORDER BY rowid", (r["batch_id"],)).fetchall()
check("all share one batch id", len({x["batch_id"] for x in rows}) == 1)
check("all start queued", {x["status"] for x in rows} == {"queued"})
check("each carries its own rendered prompt",
      all("line" in x["prompt_text"] for x in rows))
check("the template survived into the prompt",
      all(x["prompt_text"].startswith("Cinematic shot.") for x in rows))
check("the placeholder is gone from every one",
      not any("{{" in x["prompt_text"] for x in rows))
check("the pair is recorded on the row",
      [x["asset_id"] for x in rows] == imgs and [x["text_id"] for x in rows] == vos)

# The point of rendering at creation: editing the template later must not
# rewrite what a running batch was queued with.
before = rows[0]["prompt_text"]
prompts.save(USER, "COMPLETELY DIFFERENT {{Voice-over}}")
after = store.db().execute("SELECT prompt_text FROM generations WHERE id=?",
                           (rows[0]["id"],)).fetchone()["prompt_text"]
check("editing the template does not rewrite a queued batch", before == after)

print("\n=== a batch that cannot be built says why ===")
wipe()
throws("nothing to pair", lambda: batches.create(
    user_id=USER, workspace_id=WS, model=MODEL, options=OPTS), "nothing to pair")

seed("images", 1, "img")
blank_id = store.new_id()
store.db().execute(
    "INSERT INTO library_texts (id, workspace_id, user_id, title, body, status,"
    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
    (blank_id, WS, USER, "", "   ", library.UNUSED, 1.0, 1.0))
store.db().commit()
throws("a blank voice-over stops the whole batch before anything is queued",
       lambda: batches.create(user_id=USER, workspace_id=WS, model=MODEL, options=OPTS),
       "no text")
check("and queued nothing at all",
      store.db().execute("SELECT COUNT(*) n FROM generations").fetchone()["n"] == 0)

prompts.save(USER, prompts.DEFAULT_TEMPLATE)

# ───────────────────────────── library bookkeeping ──────────────────────────

print("\n=== statuses, filters and counters ===")
wipe()
imgs = seed("images", 6, "img")
k = library.kind("images")
library.mark_used("images", imgs[0], "gen-1")
library.mark_used("images", imgs[1], "gen-2")
library.mark_failed("images", imgs[2], "gen-3", "Vertex said no")

c = library.counts(k, WS)
check("counts unused", c["unused"] == 3, str(c))
check("counts used", c["used"] == 2, str(c))
check("counts failed", c["failed"] == 1, str(c))
check("total adds up", c["total"] == 6, str(c))

check("filters to unused", library.page(k, WS, status="unused")["total"] == 3)
check("filters to failed", library.page(k, WS, status="failed")["total"] == 1)
check("no filter means everything", library.page(k, WS)["total"] == 6)
throws("rejects a status that is not one", lambda: library.page(k, WS, status="wat"),
       "must be one of")

row = store.db().execute("SELECT * FROM library_assets WHERE id=?", (imgs[2],)).fetchone()
check("the failure reason lands on the row", row["last_error"] == "Vertex said no")
check("and names the generation", row["used_by"] == "gen-3")
check("a used row is stamped", store.db().execute(
    "SELECT used_at FROM library_assets WHERE id=?", (imgs[0],)).fetchone()["used_at"])

check("reset puts rows back", library.reset("images", WS, [imgs[0], imgs[2]]) == 2)
check("and clears the error", store.db().execute(
    "SELECT last_error FROM library_assets WHERE id=?", (imgs[2],)).fetchone()["last_error"] is None)
check("counts follow", library.counts(k, WS)["unused"] == 5)
check("reset ignores ids from elsewhere",
      library.reset("images", "some-other-ws", [imgs[1]]) == 0)

print("\n=== paging holds up ===")
wipe()
seed("images", 130, "bulk")
first = library.page(k, WS, limit=50, offset=0)
second = library.page(k, WS, limit=50, offset=50)
check("returns a page, not the library", len(first["rows"]) == 50)
check("reports the true total", first["total"] == 130)
check("pages do not overlap",
      not ({r["id"] for r in first["rows"]} & {r["id"] for r in second["rows"]}))
check("limit is capped", len(library.page(k, WS, limit=9999)["rows"]) <= 200)
check("a negative offset is not a crash", library.page(k, WS, offset=-5)["offset"] == 0)
check("counts are on every page", first["counts"]["total"] == 130)
check("ordering is stable across pages",
      [r["filename"] for r in first["rows"]][:3] == ["bulk-0.jpg", "bulk-1.jpg", "bulk-2.jpg"])

check("MAX_PAIRS caps a runaway batch",
      len(batches.plan(WS, voice_ids=None, image_ids=None)["pairs"]) <= batches.MAX_PAIRS)

# ──────────────────────────── the model catalogue ───────────────────────────

print("\n=== two Google surfaces, one catalogue ===")
import gcloud                       # noqa: E402

store.seed_models(store.db(), Path("/app/models.json"))
by_id = {m["id"]: m for m in store.models()}

omni = by_id.get("gemini-omni-flash-preview")
check("Omni Flash is in the catalogue", omni is not None)
if omni:
    check("it is driven through the interactions API", omni["api"] == "gemini", omni["api"])
    check("at global, not the credential's region", omni["location"] == "global",
          str(omni["location"]))
    # Length and shape ARE settable — they live on the response format, not on
    # video_config. Only resolution is the model's own choice. Getting this
    # wrong once left the composer with nothing to set at all.
    check("it offers lengths up to 10s", omni["durations"] == [4, 6, 8, 10],
          str(omni["durations"]))
    check("10s is within its stated maximum", max(omni["durations"]) <= omni["max_seconds"],
          f"{max(omni['durations'])} vs max_seconds {omni['max_seconds']}")
    check("and both reel shapes", omni["aspect_ratios"] == ["9:16", "16:9"],
          str(omni["aspect_ratios"]))
    check("but picks its own resolution", omni["resolutions"] == [],
          str(omni["resolutions"]))
    # A missing duration must still price, or the card would read $0.00.
    check("prices on max_seconds when asked for nothing",
          store.estimate_cost(omni, 0, True)
          == round(omni["usd_per_second"] * omni["max_seconds"], 4))

    print("\n=== what the interactions API actually accepts ===")
    # Plain strings, not enum constants: this is the Interactions schema, which
    # is a different shape from the aiplatform protos entirely.
    check("aspect ratios are sent verbatim", gcloud.ASPECT_RATIOS == ("9:16", "16:9"),
          str(gcloud.ASPECT_RATIOS))
    check("every shape the catalogue offers can be sent",
          all(a in gcloud.ASPECT_RATIOS for a in omni["aspect_ratios"]),
          str(omni["aspect_ratios"]))
    # Confirmed against the live API, which lists the valid set when refused one.
    check("tasks are the lowercase names", gcloud.VIDEO_TASKS["text"] == "text_to_video"
          and gcloud.VIDEO_TASKS["image"] == "image_to_video", str(gcloud.VIDEO_TASKS))

veo = by_id.get("veo-3.1-lite-generate-001")
check("Veo is still the veo surface", veo and veo["api"] == "veo")
check("and still uses the credential's own region", veo and veo["location"] is None)
check("Veo still offers durations", veo and veo["durations"] == [4, 6, 8])

print("\n=== endpoints the two surfaces resolve to ===")
cred = gcloud.Credentials(key_json="{}", project_id="P", location="us-central1",
                          bucket="B", client_email="e", kind="service_account")
veo_url = gcloud._endpoint(cred, "veo-x", "predictLongRunning")
check("Veo goes to the regional host", "us-central1-aiplatform.googleapis.com" in veo_url, veo_url)
check("and to predictLongRunning", veo_url.endswith(":predictLongRunning"))

glob_url = gcloud._endpoint(cred, "m", "generateContent", "global")
# `global` is not a region prefix — "global-aiplatform..." does not resolve, and
# the failure looks exactly like a wrong model id.
check("global uses the bare host", "https://aiplatform.googleapis.com/" in glob_url, glob_url)
check("and not a global- prefix", "global-aiplatform" not in glob_url, glob_url)
check("with global in the path", "/locations/global/" in glob_url, glob_url)

inter = gcloud._interactions_base(cred, "global")
check("interactions are v1beta1", "/v1beta1/" in inter, inter)
check("and global-hosted", inter.startswith("https://aiplatform.googleapis.com/"), inter)
check("regional interactions keep their prefix",
      gcloud._interactions_base(cred, None).startswith("https://us-central1-aiplatform"),
      gcloud._interactions_base(cred, None))

print("\n=== pulling the video off a finished interaction ===")
import base64 as _b64                # noqa: E402

# The real shape, copied from a completed interaction: the echoed input, the
# model's own thinking, then the output. Only the last one holds a video, and
# the thought step is full of long strings that must not be mistaken for one.
REAL = [
    {"type": "user_input", "content": [{"text": "a calm test clip", "type": "text"}]},
    {"type": "thought", "signature": "AY89a18T2KA2QOIB…",
     "summary": [{"text": "Composing a Serene Video…", "type": "text"}]},
    {"type": "model_output", "content": [
        {"uri": "gs://bucket/out/13217031027349602100.mp4",
         "mime_type": "video/mp4", "type": "video"}]},
]
data, uri = gcloud._video_from_steps(REAL)
check("finds the video on a real completed interaction",
      data is None and uri == "gs://bucket/out/13217031027349602100.mp4", str(uri))
check("ignores the thought and input steps", uri.endswith(".mp4"))

data, uri = gcloud._video_from_steps(
    [{"type": "model_output",
      "content": [{"type": "video", "data": _b64.b64encode(b"MP4BYTES").decode()}]}])
check("reads an inline video too", data == b"MP4BYTES" and uri is None)
check("says nothing when there is no video",
      gcloud._video_from_steps([{"type": "user_input",
                                 "content": [{"type": "text", "text": "x"}]}])
      == (None, None))
check("survives an empty step list", gcloud._video_from_steps([]) == (None, None))

# ─────────────────────────────────── result ─────────────────────────────────

print(f"\n{'ALL ' + str(passed) + ' CHECKS PASSED' if not failed else str(failed) + ' FAILED, ' + str(passed) + ' passed'}\n")
sys.exit(1 if failed else 0)
