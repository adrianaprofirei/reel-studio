"""Seed a private captions server with a person, a photo, clips and long reels
in every state the list can show. Runs inside the staging container."""
import json, os, secrets, shutil, sqlite3, subprocess, sys, time
sys.path.insert(0, "/app")
import httpx
import auth
import db as store

store.init()
EMAIL, PW = "ui-check@example.com", "ui-check-pw-4821"
auth.create_user(EMAIL, PW, "UI Check", must_change=False)
c = httpx.Client(base_url="http://127.0.0.1:8080", timeout=30)
c.post("/api/login", data={"email": EMAIL, "password": PW}).raise_for_status()
ws = c.post("/api/workspaces", json={"name": "Podcast FR"}).json()["id"]
con = sqlite3.connect("/data/jobs.db", timeout=10)
uid = con.execute("SELECT id FROM users WHERE email=?", (EMAIL,)).fetchone()[0]
now = time.time()


def ff(*a):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *a], check=True)


os.makedirs("/data/library", exist_ok=True)
os.makedirs("/data/in", exist_ok=True)
os.makedirs("/data/out", exist_ok=True)
photo = f"/data/library/{secrets.token_hex(8)}.jpg"
ff("-f", "lavfi", "-i",
   "color=c=0x6b4f3a:s=720x1280,drawbox=x=230:y=260:w=260:h=330:color=0xe8c4a0:t=fill,"
   "drawbox=x=150:y=640:w=420:h=640:color=0x24324a:t=fill", "-frames:v", "1", photo)
aid = secrets.token_hex(8)
con.execute("INSERT INTO library_assets (id, workspace_id, user_id, filename, path, mime, width,"
            " height, bytes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (aid, ws, uid, "sophie-studio.jpg", photo, "image/jpeg", 720, 1280,
             os.path.getsize(photo), now))

LINES = ["Bonjour à tous, aujourd'hui on parle de ce que personne ne vous dit jamais.",
         "J'ai passé deux ans à faire exactement le contraire de ce qu'il fallait.",
         "Et la solution m'a pris à peu près dix minutes, je vous jure.",
         "Alors je vous montre comment, étape par étape, sans rien sauter.",
         "Abonnez-vous pour la suite, on continue la semaine prochaine."]
HUES = ["0x8a5a44", "0x44708a", "0x5a8a44", "0x8a4470", "0x70708a"]


def clip(name, i, status="done", longreel_id=None, duration=10.0, created=None):
    jid = secrets.token_hex(8)
    src, out, poster = f"/data/in/{jid}.mp4", f"/data/out/{jid}.mp4", f"/data/out/{jid}.jpg"
    ff("-f", "lavfi", "-i", f"color=c={HUES[i % 5]}:s=720x1280:r=24:d={duration},"
       f"drawbox=x=230:y=260:w=260:h=330:color=0xe8c4a0:t=fill",
       "-f", "lavfi", "-i", f"sine=frequency=330:duration={duration}",
       "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
       "-shortest", src)
    shutil.copy(src, out)
    ff("-ss", "1", "-i", src, "-frames:v", "1", "-vf", "scale=360:-2", poster)
    con.execute(
        "INSERT INTO jobs (id, filename, workspace_id, user_id, status, src_path, out_path,"
        " poster_path, width, height, duration, acodec, out_bytes, caption_count, longreel_id,"
        " words, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,720,1280,?,'aac',?,?,?,?,?,?)",
        (jid, name, ws, uid, status, src, out if status == "done" else None, poster, duration,
         os.path.getsize(out) if status == "done" else None, 9 if status == "done" else None,
         longreel_id, json.dumps([{"text": "bonjour", "start": 0.2, "end": 0.6}]),
         created or now, now))
    return jid


ids = []
for i, line in enumerate(LINES):
    jid = clip(f"sophie-{i + 1:02d}.mp4", i, created=now - 3000 + i * 60)
    tid = secrets.token_hex(8)
    con.execute("INSERT INTO library_texts (id, workspace_id, user_id, title, body, created_at,"
                " updated_at) VALUES (?,?,?,?,?,?,?)", (tid, ws, uid, "", line, now, now))
    con.execute("INSERT INTO generations (id, workspace_id, user_id, model_id, prompt_text,"
                " text_id, asset_id, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?, 'done', ?, ?)",
                (jid, ws, uid, "gemini-omni-flash-preview", line, tid, aid, now - 3600, now))
    ids.append(jid)


def reel(title, kind, editor, status, parts, *, job_id=None, notes=None, error=None,
         ai=None, est=0.0, created=None, options=None):
    lid = secrets.token_hex(8)
    con.execute(
        "INSERT INTO longreels (id, workspace_id, user_id, title, kind, parts, editor, options,"
        " status, job_id, notes, ai_cost_usd, est_cost_usd, error, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (lid, ws, uid, title, kind, json.dumps(parts), editor,
         json.dumps(options or {"zoom": True, "shorten_pauses": True, "captions": True}),
         status, job_id, json.dumps(notes) if notes else None, ai, est, error,
         created or now, now))
    return lid


def gens(lid, statuses):
    parts = []
    for k, st in enumerate(statuses):
        gid = secrets.token_hex(8)
        con.execute("INSERT INTO generations (id, batch_id, workspace_id, user_id, model_id,"
                    " prompt_text, asset_id, status, created_at, updated_at)"
                    " VALUES (?,?,?,?, 'gemini-omni-flash-preview', ?, ?, ?, ?, ?)",
                    (gid, lid, ws, uid, LINES[k % 5], aid, st, now, now))
        parts.append({"id": gid, "text": f"Ligne {k + 1} du script."})
    con.execute("UPDATE longreels SET parts=? WHERE id=?", (json.dumps(parts), lid))


# done, AI editor
lr_done = reel("Ce que personne ne vous dit", "combine", "gemini", "done",
               [{"id": j, "text": t} for j, t in zip(ids, LINES)], ai=0.0241, est=0.03,
               created=now - 900,
               notes=["50.0s of clips became 38.4s: 11.6s of silence and pauses removed, 9 cuts.",
                      "Edited by Gemini.", "Tightened the delivery and removed a false start in clip 3.",
                      "Clip 4 — voice change: the voice is slightly deeper than in clips 1–3.",
                      "Gemini cost about $0.024 (31,204 tokens in, 2,410 out)."])
jd = clip("Long reel - Ce que personne ne vous dit.mp4", 0, longreel_id=lr_done, duration=38.4)
con.execute("UPDATE longreels SET job_id=? WHERE id=?", (jd, lr_done))
# cutting right now
lr_edit = reel("Deux ans à faire le contraire", "generate", "rules", "editing", [], est=4.0,
               created=now - 300)
gens(lr_edit, ["done"] * 4)
je = clip("Long reel - Deux ans a faire le contraire.mp4", 1, status="editing",
          longreel_id=lr_edit, duration=40.0)
con.execute("UPDATE longreels SET job_id=? WHERE id=?", (je, lr_edit))
# clips still being made
lr_wait = reel("Épisode 2 — la méthode", "generate", "gemini", "waiting", [], est=10.03,
               created=now - 120)
gens(lr_wait, ["done"] * 6 + ["failed"] + ["generating"] * 3)
# needs a person
lr_need = reel("Épisode 3 — les erreurs", "generate", "rules", "needs_attention", [], est=8.0,
               created=now - 2000, error="2 of 8 clips failed. Retry them, or delete this reel.")
gens(lr_need, ["done"] * 6 + ["failed"] * 2)
# failed
reel("Test — trois clips", "combine", "rules", "failed",
     [{"id": j, "text": t} for j, t in zip(ids[:3], LINES)], created=now - 5000,
     error="clip 2's original file is gone — sources are kept for 72 hours")
con.commit()
print(json.dumps({"ws": ws, "email": EMAIL, "pw": PW}))
