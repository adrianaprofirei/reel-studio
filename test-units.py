#!/usr/bin/env python3
"""Unit tests for the batch pipeline's decision-making, against a temp database.

Everything here is the logic that decides what gets generated and what it costs,
which is the part a bug in would be expensive rather than annoying. Run it
inside the image so the imports resolve the same way they do in production:

    docker run --rm -v "$PWD:/w" -w /w -e DATA_DIR=/tmp/units \\
      captions-api:latest python /w/test-units.py
"""

import json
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

# ─────────────────────────────── long reels ─────────────────────────────────

import longreel as lr   # noqa: E402

print("\n=== long reel: splitting a script into clip-sized lines ===")

script = ("Bonjour à tous ! Aujourd'hui on parle de rencontres après 50 ans. "
          "C'est un sujet que beaucoup évitent, mais pas nous. "
          "« Est-ce qu'il est trop tard ? » Non. Jamais.\n\n"
          "Il y a 3.5 millions de célibataires en France, et la moitié a plus de cinquante ans, "
          "ce qui veut dire que vous êtes loin d'être seuls, croyez-moi, vraiment très loin.")
segs = lr.split_script(script, 130)
check("every line fits a clip", all(len(x) <= 130 for x in segs), str([len(x) for x in segs]))
check("nothing is lost or reordered",
      " ".join(" ".join(segs).split()) == " ".join(script.split()), " | ".join(segs))
check("short sentences share a clip", segs[0].startswith("Bonjour à tous ! Aujourd'hui"), segs[0])
check("a decimal is not a sentence end",
      any("3.5 millions" in x for x in segs), " | ".join(segs))
check("a quoted question stays whole",
      any("« Est-ce qu'il est trop tard ? »" in x for x in segs), " | ".join(segs))
long = "mot " * 80
check("an endless sentence is cut between words",
      all(len(x) <= 60 and not x.startswith(" ") for x in lr.split_script(long, 60)))
check("blank in, nothing out", lr.split_script("   \n\n ", 130) == [])
check("the limit is clamped", all(len(x) <= 400 for x in lr.split_script("a " * 600, 10_000)))


print("\n=== long reel: the free editor ===")

def W(text, a, b):
    return {"text": text, "start": a, "end": b}

timeline = [{"i": 0, "offset": 0.0, "dur": 10.0}, {"i": 1, "offset": 10.0, "dur": 10.0},
            {"i": 2, "offset": 20.0, "dur": 10.0}]
segments = lr.segments_of(timeline)
words = [W("bonjour", 1.50, 1.90), W("à", 1.95, 2.05), W("tous", 2.10, 2.50),
         # a 2.0s pause inside clip 0
         W("aujourd'hui", 4.50, 5.10), W("on", 5.15, 5.30), W("parle", 5.35, 5.80),
         # clip 1: speech from 11.0 to 17.0, no long pause
         W("de", 11.00, 11.20), W("rencontres", 11.25, 12.00), W("après", 12.05, 12.40),
         W("cinquante", 12.45, 13.20), W("ans", 16.60, 17.00)]
# clip 2 has no words at all
pieces, notes = lr.rules_edl(segments, words, shorten_pauses=True, pause_max=0.55)
on_grid = all(abs(p["start"] * 24 - round(p["start"] * 24)) < 1e-4 and
              abs(p["end"] * 24 - round(p["end"] * 24)) < 1e-4 for p in pieces)
check("every cut is on a frame", on_grid, str(pieces))
check("pieces stay inside their clip",
      all(segments[p["seg"]]["start"] <= p["start"] < p["end"] <= segments[p["seg"]]["end"]
          for p in pieces))
first = pieces[0]
check("dead air before the first word is cut",
      1.25 < first["start"] <= 1.38 + 1e-6, str(first))
clip0 = [p for p in pieces if p["seg"] == 0]
check("a long pause is shortened, not kept", len(clip0) == 2, str(clip0))
check("...and leaves a natural breath",
      0.2 < (clip0[1]["start"] - clip0[0]["end"]) < 2.0 and
      (clip0[0]["end"] - 2.5) + (4.5 - clip0[1]["start"]) < 0.4, str(clip0))
clip1 = [p for p in pieces if p["seg"] == 1]
check("the pause before 'ans' (3.4s) goes too", len(clip1) == 2, str(clip1))
check("the last word keeps its tail",
      clip1[-1]["end"] >= 17.0 + 0.15, str(clip1))
clip2 = [p for p in pieces if p["seg"] == 2]
check("a clip with no speech is kept whole",
      clip2 == [{"seg": 2, "start": 20.0, "end": 30.0}], str(clip2))
check("...and says so", any("Clip 3" in n for n in notes), str(notes))
kept_words = lr.remap_words(words, pieces)
check("no word is lost by the cut", len(kept_words) == len(words),
      f"{len(kept_words)} of {len(words)}")
plain, _ = lr.rules_edl(segments, words, shorten_pauses=False)
check("with pauses kept, one piece per clip", len(plain) == 3, str(plain))
check("pause_max is respected",
      len([p for p in lr.rules_edl(segments, words, pause_max=2.5)[0] if p["seg"] == 0]) == 1)


print("\n=== long reel: words follow the cut ===")

new = lr.remap_words(words, pieces)
check("words stay in order", all(a["start"] <= b["start"] for a, b in zip(new, new[1:])))
total = lr.seconds(pieces)
check("words stay inside the cut", all(0 <= w["start"] < w["end"] <= total + 1e-6 for w in new),
      f"total {total}")
p0 = pieces[0]
check("the first word lands at its offset into the first piece",
      abs(new[0]["start"] - (1.50 - p0["start"])) < 1e-3, f"{new[0]} vs {p0}")
idx = next(i for i, w in enumerate(words) if w["text"] == "aujourd'hui")
expect = (clip0[0]["end"] - clip0[0]["start"]) + (4.50 - clip0[1]["start"])
check("a word after a removed pause moves up by exactly the removed time",
      abs(new[idx]["start"] - expect) < 1e-3, f"{new[idx]['start']} vs {expect}")
cut_one = [{"seg": 0, "start": 0.0, "end": 1.0}, {"seg": 0, "start": 2.0, "end": 3.0}]
check("a word whose middle was cut away goes",
      [w["text"] for w in lr.remap_words([W("a", 0.2, 0.4), W("gone", 1.2, 1.8),
                                          W("b", 2.2, 2.4)], cut_one)] == ["a", "b"])
check("zoom alternates when asked",
      [p["zoom"] for p in lr.assign_zoom([dict(p) for p in pieces], True)][:4] == [False, True, False, True])
check("and never when not", not any(p["zoom"] for p in lr.assign_zoom([dict(p) for p in pieces], False)))


print("\n=== long reel: an AI's cut list is checked, not trusted ===")

good = [{"start": 1.3, "end": 2.65}, {"start": 4.4, "end": 6.0},
        {"start": 10.8, "end": 13.4}, {"start": 16.5, "end": 17.3}, {"start": 20.0, "end": 30.0}]
ok = lr.validate_edl(good, segments, words)
check("a sensible list is accepted", len(ok) == 5, str(ok))
check("...on the frame grid",
      all(abs(p["end"] * 24 - round(p["end"] * 24)) < 1e-4 for p in ok))
inside = [{"start": 1.7, "end": 6.0}, {"start": 10.8, "end": 30.0}]
fixed = lr.validate_edl(inside, segments, words)
check("an edge inside a word is moved out to keep the word",
      fixed[0]["start"] <= 1.45, str(fixed[0]))
spans = lr.validate_edl([{"start": 8.0, "end": 12.5}, {"start": 0, "end": 8.0},
                         {"start": 12.0, "end": 30}], segments, words)
check("ranges across a clip boundary are split at it",
      all(segments[p["seg"]]["start"] <= p["start"] and p["end"] <= segments[p["seg"]]["end"]
          for p in spans), str(spans))
check("overlaps are merged", len([p for p in spans if p["seg"] == 0]) == 1, str(spans))
throws("an empty answer is refused", lambda: lr.validate_edl([], segments, words), "no ranges")
throws("garbage is refused", lambda: lr.validate_edl([{"start": "x"}, {"end": 3}], segments, words),
       "usable")
throws("keeping almost nothing is refused",
       lambda: lr.validate_edl([{"start": 1.4, "end": 2.6}], segments, words), "kept only")
throws("dropping most of the words is refused",
       lambda: lr.validate_edl([{"start": 0, "end": 3}, {"start": 20, "end": 30}],
                               segments, words), "dropped")
out_of_range = lr.validate_edl([{"start": -5, "end": 9e9}], segments, words)
check("ranges are clamped to the reel",
      out_of_range[0]["start"] == 0.0 and out_of_range[-1]["end"] == 30.0, str(out_of_range))
check("options are cleaned",
      lr.clean_options({"zoom": 0, "pause_max": "99", "captions": 1}) ==
      {"zoom": False, "shorten_pauses": True, "captions": True, "pause_max": 3.0})
check("bad option values fall back", lr.clean_options("nope")["pause_max"] == lr.DEFAULT_PAUSE_MAX)


print("\n=== long reel: the rows ===")

lr_id = lr.create(user_id=USER, workspace_id=WS, kind="combine",
                  parts=[{"id": "a" * 16, "text": "x"}, {"id": "b" * 16, "text": "y"}],
                  editor="nonsense", options={"zoom": False}, title="t", status="queued")
row = lr.get(lr_id)
check("an unknown editor becomes the free one", row["editor"] == "rules")
check("options are stored cleaned", json.loads(row["options"])["zoom"] is False)
d = lr.as_json(row)
check("as_json counts the parts", d["parts"] == 2 and d["texts"] == ["x", "y"], str(d))
listing = lr.list_for(WS)
check("listed in its workspace", listing["total"] >= 1 and listing["any_active"])
check("not in another", lr.list_for("ws-nope")["total"] == 0)
check("its id is recognised as a long reel batch", lr.is_longreel_batch(lr_id))
check("a plain batch id is not", not lr.is_longreel_batch("f" * 16))

# ─────────────────────── rewrite a refused long-reel line ───────────────────────
print("\n== rewrite a refused long-reel line ==")
import time as _t
_now = _t.time()
_ids = ["c" * 15 + str(i) for i in range(3)]
_lines = ["Bonjour à tous.", "Comme disait Brad Pitt, l'amour est simple.", "À demain."]
_TPL = "A woman speaks to camera. She says: \"{}\" Warm light."
for _i, (_g, _l) in enumerate(zip(_ids, _lines)):
    store.db().execute(
        "INSERT INTO generations (id, batch_id, workspace_id, user_id, model_id, prompt_text, status, "
        "error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_g, "lrw", WS, USER, "veo-3.1-lite", _TPL.format(_l), "failed" if _i == 1 else "done",
         "the model reported failed: prominent individuals" if _i == 1 else None, _now, _now))
store.db().commit()
_lw = lr.create(user_id=USER, workspace_id=WS, kind="generate",
                parts=[{"id": g, "text": l} for g, l in zip(_ids, _lines)],
                editor="rules", options={}, title="w", status="needs_attention")
_j = lr.as_json(lr.get(_lw))
check("the reel lists the refused clip with its line and reason",
      [(f["n"], f["text"]) for f in _j["failed_parts"]] == [(2, _lines[1])]
      and "prominent" in _j["failed_parts"][0]["error"], str(_j.get("failed_parts")))
_fallback = []
lr.rewrite_part(lr.get(_lw), _ids[1], "  Comme on dit,   l'amour est simple. ",
                lambda t: _fallback.append(t) or "x")
_g1 = store.db().execute("SELECT status, prompt_text, error FROM generations WHERE id=?", (_ids[1],)).fetchone()
check("the new line replaces the old one inside the clip's own prompt",
      _g1["prompt_text"] == _TPL.format("Comme on dit, l'amour est simple.") and not _fallback, _g1["prompt_text"])
check("that clip is queued again, its error cleared", _g1["status"] == "queued" and _g1["error"] is None)
_r = lr.get(_lw)
check("the reel keeps the new line and waits for the clip",
      _r["status"] == "waiting" and json.loads(_r["parts"])[1]["text"] == "Comme on dit, l'amour est simple.")
check("the other clips are untouched",
      [x["status"] for x in store.db().execute(
          f"SELECT status FROM generations WHERE id IN ('{_ids[0]}','{_ids[2]}')")] == ["done", "done"])
for _label, _args in (("an empty line", (_ids[1], "   ")),
                      ("a clip that did not fail", (_ids[0], "nouveau")),
                      ("a clip of another reel", ("d" * 16, "nouveau")),
                      ("a line too long for one clip", (_ids[1], "x" * (lr.MAX_SEGMENT_CHARS + 1)))):
    store.db().execute("UPDATE generations SET status='failed' WHERE id=?", (_ids[1],)); store.db().commit()
    try:
        lr.rewrite_part(lr.get(_lw), *_args, lambda t: t)
        check(f"refuses {_label}", False)
    except lr.LongReelError:
        check(f"refuses {_label}", True)

# ─────────────────────────────── caption styles ────────────────────────────────
print("\n== caption styles ==")
import re as _re
import caption_styles as cs
_gen = open("/w/workflow/ass-generator.js", encoding="utf-8").read()
_at = _gen.index("const PRESETS = {")
_presets = _re.findall(r"^  (\w+): \{", _gen[_at:_gen.index("\n};", _at)], _re.M)
check("the app offers exactly the generator's styles", [k for k, _, _ in cs.STYLES] == _presets,
      f"{[k for k, _, _ in cs.STYLES]} vs {_presets}")
check("classic is the default and the fallback",
      cs.DEFAULT == "classic" and cs.clean(None) == "classic" and cs.clean("nope") == "classic"
      and cs.clean(["box"]) == "classic" and cs.clean("neon") == "neon")
from pathlib import Path as _P
_missing = [f"{k}.{e}" for k, _, _ in cs.STYLES for e in ("jpg", "mp4")
            if not (_P("/w/app/static/styles") / f"{k}.{e}").is_file()]
check("every style has its preview", not _missing, ", ".join(_missing))
_l = cs.listing(_P("/w/app/static"))
check("preview URLs are relative and versioned",
      all(x["poster"].startswith("static/styles/") and "?v=" in x["video"] and "?v=0" not in x["video"] for x in _l))
_cols = lambda t: {r["name"] for r in store.db().execute(f"PRAGMA table_info({t})")}
check("jobs and workspaces carry caption_style",
      "caption_style" in _cols("jobs") and "caption_style" in _cols("workspaces"))

# ─────────────────────────────────── result ─────────────────────────────────

print(f"\n{'ALL ' + str(passed) + ' CHECKS PASSED' if not failed else str(failed) + ' FAILED, ' + str(passed) + ' passed'}\n")
sys.exit(1 if failed else 0)
