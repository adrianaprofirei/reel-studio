"""On top of seed.py: more workspaces, a fuller library, clips in every state,
finished image edits and a few people, so every screen has something to show."""
import json, os, secrets, shutil, sqlite3, subprocess, sys, time
sys.path.insert(0, "/app")
import httpx, auth
import db as store
store.init()
EMAIL, PW = "ui-check@example.com", "ui-check-pw-4821"
con = sqlite3.connect("/data/jobs.db", timeout=10)
uid, = con.execute("SELECT id FROM users WHERE email=?", (EMAIL,)).fetchone()
con.execute("UPDATE users SET is_admin=1, name='Alex' WHERE id=?", (uid,))
con.commit()
c = httpx.Client(base_url="http://127.0.0.1:8080", timeout=30)
c.post("/api/login", data={"email": EMAIL, "password": PW}).raise_for_status()
ws, = con.execute("SELECT id FROM workspaces WHERE owner_id=?", (uid,)).fetchone()
others = [c.post("/api/workspaces", json={"name": n}).json()["id"] for n in ("fr", "it", "es")]
for n, e in (("Maria", "maria@example.com"), ("Andrei", "andrei@example.com")):
    auth.create_user(e, "placeholder-pw-123", n, must_change=False)
# two first sign-ins (one per viewport), to walk the forced password change
for tag in ("d", "m"):
    auth.create_user(f"first-{tag}@example.com", "temporary-pw-123", "Marc", must_change=True)
now = time.time()

def ff(*a):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *a], check=True)

SKIN = ["0xe8c4a0", "0xd9a77f", "0xc58c64", "0xf0d0b4", "0xb57a55", "0xe2b48e"]
BG = ["0x3a4a6b", "0x6b4f3a", "0x2f5d50", "0x5b3a6b", "0x6b3a44", "0x3a6b67", "0x4f4f63", "0x6b5f3a"]
TOP = ["0x24324a", "0x7a2e3b", "0x2e5e7a", "0x1f1f24", "0xc7b9a6", "0x3f6b3a"]

def portrait(i, w=720, h=1280):
    p = f"/data/library/{secrets.token_hex(8)}.jpg"
    ff("-f", "lavfi", "-i",
       f"color=c={BG[i % 8]}:s={w}x{h},"
       f"drawbox=x={w*0.32:.0f}:y={h*0.2:.0f}:w={w*0.36:.0f}:h={h*0.26:.0f}:color={SKIN[i % 6]}:t=fill,"
       f"drawbox=x={w*0.2:.0f}:y={h*0.5:.0f}:w={w*0.6:.0f}:h={h*0.5:.0f}:color={TOP[i % 6]}:t=fill",
       "-frames:v", "1", p)
    return p

def asset(wsid, name, i, status="unused", created=None):
    p = portrait(i)
    aid = secrets.token_hex(8)
    con.execute("INSERT INTO library_assets (id, workspace_id, user_id, filename, path, mime, width,"
                " height, bytes, created_at, status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (aid, wsid, uid, name, p, "image/jpeg", 720, 1280, os.path.getsize(p),
                 created or now, status))
    return aid

names = ["claire-kitchen.jpg", "nadia-sofa.jpg", "elodie-cafe.jpg", "sophie-studio-2.jpg",
         "camille-office.jpg", "lea-window.jpg", "ines-garden.jpg", "julie-podcast.jpg",
         "manon-street.jpg", "chloe-car.jpg", "emma-desk.jpg"]
srcs = []
for i, n in enumerate(names):
    srcs.append(asset(ws, n, i + 1, status="used" if i < 4 else "unused", created=now - 86400 * 3 + i * 600))
for k, o in enumerate(others):
    for i in range(3 + k):
        asset(o, f"photo-{i + 1:03d}.jpg", i + k)

# finished and failed image edits (before -> after)
for i, (st, prompt) in enumerate([
        ("done", "Place her in a professional podcast studio. Keep her exactly as she is."),
        ("done", "Make the lighting warm golden hour. Keep everything else identical."),
        ("done", "Change the background to a bright modern kitchen."),
        ("failed", "Place her in a professional podcast studio. Keep her exactly as she is.")]):
    out = asset(ws, f"Edited - {names[i][:-4]}.jpg", i + 5, created=now - 1200 + i * 60) if st == "done" else None
    con.execute("INSERT INTO image_gens (id, workspace_id, user_id, model_id, prompt_text, source_asset_id,"
                " aspect_ratio, image_size, status, asset_id, est_cost_usd, error, error_hint,"
                " created_at, updated_at, attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (secrets.token_hex(8), ws, uid, "gemini-3-pro-image", prompt, srcs[i], "9:16", "1K", st, out,
                 0.134, None if st == "done" else "the model stopped early: IMAGE_SAFETY",
                 None if st == "done" else "The model declined this picture. Try different wording.",
                 now - 1300 + i * 60, now - 1200 + i * 60))

# clips in the states the list shows
HUES = ["0x8a5a44", "0x44708a", "0x5a8a44", "0x8a4470", "0x70708a", "0x8a7a44"]
def clip(name, i, status, created, err=None, downloaded=False):
    jid = secrets.token_hex(8)
    src, out, poster = f"/data/in/{jid}.mp4", f"/data/out/{jid}.mp4", f"/data/out/{jid}.jpg"
    ff("-f", "lavfi", "-i", f"color=c={HUES[i % 6]}:s=720x1280:r=24:d=6,"
       f"drawbox=x=230:y=260:w=260:h=330:color={SKIN[i % 6]}:t=fill,"
       f"drawbox=x=150:y=640:w=420:h=640:color={TOP[i % 6]}:t=fill",
       "-f", "lavfi", "-i", "sine=frequency=300:duration=6",
       "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", src)
    ff("-ss", "1", "-i", src, "-frames:v", "1", "-vf", "scale=360:-2", poster)
    done = status == "done"
    if done: shutil.copy(src, out)
    con.execute("INSERT INTO jobs (id, filename, workspace_id, user_id, status, src_path, out_path,"
                " poster_path, width, height, duration, acodec, out_bytes, caption_count, error,"
                " downloaded_at, words, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,720,1280,6.0,'aac',?,?,?,?,?,?,?)",
                (jid, name, ws, uid, status, src, out if done else None, poster,
                 os.path.getsize(out) if done else None, 7 if done else None, err,
                 now - 600 if downloaded else None,
                 json.dumps([{"text": w, "start": 0.3 + k * 0.42, "end": 0.66 + k * 0.42}
                             for k, w in enumerate("Honnêtement, trouver quelqu'un aujourd'hui, c'est presque plus dur qu'avant.".split())]),
                 created, now))
for i, (n, st, err, dl) in enumerate([
        ("claire-kitchen_omni.mp4", "rendering", None, False),
        ("nadia-sofa_omni.mp4", "transcribing", None, False),
        ("elodie-cafe_omni.mp4", "queued", None, False),
        ("camille-office_omni.mp4", "failed", "no speech found — captions need a voice", False),
        ("lea-window_omni.mp4", "done", None, True),
        ("ines-garden_omni.mp4", "done", None, True)]):
    clip(n, i, st, now - 60 * (i + 1), err, dl)
con.commit()
print(json.dumps({"ws": ws, "others": others}))
