"""Clip Studio: web app + background worker for Agent HQ floor 1.

Pages (phone/tablet friendly):  /  add videos and watch jobs   /trending  Trend Scout finds
                                 /review  approve clips   /approved  download & post
API (used by n8n):  POST /api/jobs   GET /api/jobs   GET /api/clips?status=approved   GET /api/status
                    GET /api/finds   POST /api/finds/{video_id}/clip   POST /api/scout/run
"""
import html
import json
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import cookies, pipeline, scout
from .store import Store

DATA = pipeline.DATA
KEEP_SOURCE = os.environ.get("KEEP_SOURCE", "false").lower() == "true"
DEFAULT_CLIPS = int(os.environ.get("DEFAULT_CLIPS", "5"))
(DATA / "jobs").mkdir(parents=True, exist_ok=True)
(DATA / "uploads").mkdir(parents=True, exist_ok=True)

store = Store(DATA / "clipper.db")
app = FastAPI(title="Clip Studio")
app.mount("/files", StaticFiles(directory=str(DATA / "jobs")), name="files")


# ---------------- worker ----------------

def run_job(job):
    job_id = job["id"]
    settings = json.loads(job["settings"] or "{}")
    folder = DATA / "jobs" / str(job_id)
    folder.mkdir(parents=True, exist_ok=True)
    src = job["source"]
    store.update_job(job_id, status="running", step="Getting the video", error="")
    if src.startswith("upload:"):
        video = Path(src[len("upload:"):])
        title = job["title"] or video.stem
    else:
        store.update_job(job_id, step="Downloading the video")
        video, title = pipeline.download(src, folder)
    store.update_job(job_id, title=title)
    pipeline.has_video_stream(video)
    mins = pipeline.duration(video) / 60

    store.update_job(job_id, step=f"Transcribing {mins:.0f} min of audio (long videos take a while)")
    transcript_file = folder / "transcript.json"
    if transcript_file.exists():
        transcript = json.loads(transcript_file.read_text())
    else:
        transcript = pipeline.transcribe(video)
        transcript_file.write_text(json.dumps(transcript))

    store.update_job(job_id, step="Picking the best moments")
    n = int(settings.get("clips") or DEFAULT_CLIPS)
    picks, who = pipeline.pick_moments(transcript, n, title, settings.get("rules", ""))
    if not picks:
        raise RuntimeError("No good moments were found in this video.")

    for i, c in enumerate(picks, 1):
        store.update_job(job_id, step=f"Cutting clip {i} of {len(picks)}")
        name = f"clip{i:02d}"
        mp4, thumb = pipeline.cut_clip(video, transcript, c, folder / "clips", name,
                                       settings.get("mode", "blur"), settings.get("watermark", ""))
        tag = settings.get("tag", "").strip()
        if tag and tag not in c["hashtags"]:
            c["hashtags"].append(tag)
        store.add_clip(job_id, c, f"{job_id}/clips/{mp4.name}", f"{job_id}/clips/{thumb.name}")

    if not KEEP_SOURCE:
        video.unlink(missing_ok=True)
    store.update_job(job_id, status="done", step=f"Done: {len(picks)} clips ready to review (picked by {who})")


def worker():
    store.reset_running()
    while True:
        job = store.next_job()
        if not job:
            time.sleep(3)
            continue
        try:
            run_job(dict(job))
        except Exception as e:  # keep the worker alive; show the reason on the job
            traceback.print_exc()
            store.update_job(job["id"], status="failed", step="Failed", error=str(e)[:500])


def clip_find(f) -> int | None:
    """Send a Trend Scout find to the clipping queue, using its campaign channel's settings."""
    if store.job_exists(f["url"]):
        store.set_find(f["video_id"], status="sent")
        return None
    camp = json.loads(f["campaign"]) if f.get("campaign") else {}
    settings = {"clips": int(camp.get("clips") or DEFAULT_CLIPS), "mode": "blur",
                "watermark": camp.get("watermark", ""), "tag": camp.get("tag", ""), "rules": ""}
    job_id = store.add_job(f["url"], camp.get("campaign", ""), settings, title=f["title"])
    store.set_find(f["video_id"], status="sent", job_id=job_id)
    return job_id


@app.on_event("startup")
def start_worker():
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=scout.loop, args=(store, clip_find), daemon=True).start()


# ---------------- API ----------------

class JobIn(BaseModel):
    url: str
    campaign: str = ""
    clips: int = DEFAULT_CLIPS
    mode: str = "blur"
    watermark: str = ""
    tag: str = ""
    rules: str = ""


@app.post("/api/jobs")
def api_add_job(job: JobIn):
    if store.job_exists(job.url):
        return JSONResponse({"skipped": True, "reason": "This video is already in the system."}, status_code=409)
    settings = job.model_dump(exclude={"url", "campaign"})
    return {"id": store.add_job(job.url, job.campaign, settings)}


@app.get("/api/jobs")
def api_jobs():
    return store.jobs()


@app.get("/api/clips")
def api_clips(status: str | None = None):
    return store.clips(status)


@app.post("/api/clips/{clip_id}/{action}")
def api_clip_action(clip_id: int, action: str):
    status = {"approve": "approved", "reject": "rejected", "posted": "posted", "pending": "pending"}.get(action)
    if not status or not store.get_clip(clip_id):
        raise HTTPException(404, "Unknown clip or action")
    store.set_clip_status(clip_id, status)
    return {"ok": True, "status": status}


@app.get("/api/status")
def api_status():
    return {"counts": store.counts(), "jobs": store.jobs(10)}


@app.get("/api/finds")
def api_finds(status: str = "new", campaign_only: bool = False):
    return store.finds(status, campaign_only)


@app.post("/api/finds/{video_id}/{action}")
def api_find_action(video_id: str, action: str):
    f = store.get_find(video_id)
    if not f or action not in ("clip", "dismiss", "restore"):
        raise HTTPException(404, "Unknown video or action")
    if action == "clip":
        return {"ok": True, "job_id": clip_find(f)}
    store.set_find(video_id, status="dismissed" if action == "dismiss" else "new")
    return {"ok": True}


@app.post("/api/scout/run")
def api_scout_run():
    return {"started": scout.run_in_background(store, clip_find)}


@app.get("/api/scout")
def api_scout():
    return {"running": scout.state["running"], "last_run": scout.state["last_run"],
            "last_result": scout.state["last_result"], "settings": scout.load_settings()}


# ---------------- pages ----------------

CSS = """
:root{--bg:#121829;--panel:#1c2439;--room:#252f4a;--line:#34405f;--ink:#eef0f7;--muted:#9ba4bf;--lamp:#ffc35c;--good:#5fd39a;--bad:#ff7a7a;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:var(--lamp)}nav{display:flex;gap:6px;flex-wrap:wrap;padding:12px 16px;background:#161d30;border-bottom:1px solid var(--line);align-items:center}
nav b{margin-right:auto;color:var(--lamp);letter-spacing:.12em}nav a{text-decoration:none;color:var(--ink);padding:6px 12px;border-radius:8px;border:1px solid var(--line)}
nav a.on{background:var(--room);border-color:var(--lamp)}main{max-width:1100px;margin:0 auto;padding:16px;display:grid;gap:16px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}h1,h2{margin:0 0 10px}
label{display:grid;gap:4px;font-size:14px;color:var(--muted)}input,select,textarea{font:inherit;color:var(--ink);background:#0d1322;border:1px solid var(--line);border-radius:8px;padding:9px}
.form{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}.wide{grid-column:1/-1}
button,.btn{font:inherit;cursor:pointer;color:var(--ink);background:var(--room);border:1px solid var(--line);border-radius:8px;padding:8px 14px;text-decoration:none;display:inline-block}
button.go{background:#3a2f12;border-color:var(--lamp)}button.yes{background:#1e3b2e;border-color:#2f6b4f}button.no{background:#3a2226;border-color:#6b3540}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
.pill{font-size:12px;font-weight:600;padding:2px 8px;border-radius:99px;background:var(--room)}.done{color:var(--good)}.failed{color:var(--bad)}.running{color:var(--lamp)}
.grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fill,minmax(250px,1fr))}.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden;display:grid}
.card video{width:100%;aspect-ratio:9/16;background:#000;display:block}.card .body{padding:12px;display:grid;gap:8px}.muted{color:var(--muted);font-size:13px}
.row{display:flex;gap:8px;flex-wrap:wrap}.find{display:grid;grid-template-columns:160px 1fr;gap:12px;padding:12px 0;border-bottom:1px solid var(--line)}
.find img{width:160px;aspect-ratio:16/9;object-fit:cover;border-radius:8px;background:#000}.find:last-child{border-bottom:0}
.score{font-weight:700;color:var(--lamp)}.ok{background:#1e3b2e;color:var(--good)}.warn{background:#3a2f12;color:var(--lamp)}
details summary{cursor:pointer;color:var(--lamp)}@media(max-width:560px){.find{grid-template-columns:1fr}.find img{width:100%}}textarea{width:100%;min-height:90px;font-size:14px}.empty{color:var(--muted);text-align:center;padding:30px;border:1px dashed var(--line);border-radius:12px}
"""


def page(title, body, active="", refresh=False):
    c = store.counts()
    links = [("/", "Add video", "add"), ("/trending", f"Trending ({c.get('finds_new', 0)})", "trending"), ("/review", f"Review ({c.get('pending', 0)})", "review"),
             ("/approved", f"Approved ({c.get('approved', 0)})", "approved"), ("/keys", "Test AI keys", "keys"),
             ("/cookies", "Cookies" + (" ⚠" if cookies.status().get("problem") else ""), "cookies")]
    nav = "".join(f'<a href="{h}" class="{"on" if k == active else ""}">{t}</a>' for h, t, k in links)
    meta = '<meta http-equiv="refresh" content="15">' if refresh else ""
    return HTMLResponse(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{meta}<title>{title} · Clip Studio</title>
<style>{CSS}</style></head><body><nav><b>CLIP STUDIO</b>{nav}</nav><main>{body}</main>
<script>function copyText(id,btn){{const t=document.getElementById(id);navigator.clipboard.writeText(t.value).then(()=>{{btn.textContent='Copied'}}).catch(()=>{{t.select()}})}}</script>
</body></html>""")


e = html.escape


@app.get("/", response_class=HTMLResponse)
def home():
    jobs = store.jobs()
    rows = "".join(
        f"<tr><td>#{j['id']}</td><td>{e(j['title'] or j['source'][:60])}<div class='muted'>{e(j['campaign'])}</div>"
        f"{'<div class=failed>' + e(j['error']) + '</div>' if j['error'] else ''}"
        f"{'<a class=btn href=/cookies>Fix: upload cookies</a>' if 'Cookies page' in (j['error'] or '') else ''}</td>"
        f"<td><span class='pill {j['status']}'>{j['status']}</span><div class='muted'>{e(j['step'])}</div></td>"
        f"<td>{'<form method=post action=/job/' + str(j['id']) + '/retry><button>Retry</button></form>' if j['status'] == 'failed' else ''}</td></tr>"
        for j in jobs) or "<tr><td colspan=4 class=muted>No videos yet. Add one above.</td></tr>"
    busy = any(j["status"] in ("queued", "running") for j in jobs)
    body = f"""
<section class="panel"><h1>Add a long video</h1>
<p class="muted">Paste a link, or upload a file from your tablet. Only clip videos a campaign allows you to clip.</p>
<form class="form" method="post" action="/add" enctype="multipart/form-data">
 <label class="wide">Video link (YouTube, Twitch VOD, Kick, etc.)<input name="url" type="url" placeholder="https://..."></label>
 <label class="wide">…or upload a video file<input name="file" type="file" accept="video/*"></label>
 <label>Campaign name<input name="campaign" placeholder="e.g. Money Mindset Show"></label>
 <label>How many clips<input name="clips" type="number" min="1" max="15" value="{DEFAULT_CLIPS}"></label>
 <label>Vertical style<select name="mode"><option value="blur">Fit whole frame (blurred background)</option><option value="crop">Fill screen (crop the sides)</option></select></label>
 <label>On-screen text (campaign watermark)<input name="watermark" placeholder="e.g. @moneymindsetshow"></label>
 <label>Required hashtag<input name="tag" placeholder="e.g. #moneymindsetclips"></label>
 <label class="wide">Campaign rules for the AI editor (optional)<input name="rules" placeholder="e.g. no swearing, must mention the guest's name"></label>
 <div class="wide"><button class="go">Start clipping</button></div>
</form></section>
<section class="panel"><h2>Jobs</h2><table><tr><th></th><th>Video</th><th>Status</th><th></th></tr>{rows}</table>
{'<p class=muted>This page refreshes every 15 seconds while work is in progress.</p>' if busy else ''}</section>"""
    return page("Add video", body, "add", refresh=busy)


@app.post("/add")
async def add(url: str = Form(""), campaign: str = Form(""), clips: int = Form(DEFAULT_CLIPS),
              mode: str = Form("blur"), watermark: str = Form(""), tag: str = Form(""), rules: str = Form(""),
              file: UploadFile | None = File(None)):
    settings = {"clips": clips, "mode": mode, "watermark": watermark, "tag": tag, "rules": rules}
    if file is not None and file.filename:
        ext = Path(file.filename).suffix.lower() or ".mp4"
        dest = DATA / "uploads" / f"{uuid.uuid4().hex}{ext}"
        with dest.open("wb") as f:
            shutil.copyfileobj(file.file, f, length=4 * 1024 * 1024)
        store.add_job(f"upload:{dest}", campaign, settings, title=Path(file.filename).stem)
    elif url.strip():
        if not store.job_exists(url.strip()):
            store.add_job(url.strip(), campaign, settings)
    return RedirectResponse("/", status_code=303)


def _ago(ts):
    if not ts:
        return "never"
    m = (time.time() - ts) / 60
    return "just now" if m < 1 else f"{m:.0f} min ago" if m < 90 else f"{m / 60:.0f} h ago" if m < 2880 else f"{m / 1440:.0f} days ago"


def find_row(f):
    camp = json.loads(f["campaign"]) if f["campaign"] else None
    badge = (f"<span class='pill ok'>Campaign: {e(camp.get('campaign', ''))}</span>" if camp
             else "<span class='pill warn'>Check permission before clipping</span>")
    vid = e(f["video_id"])
    if f["status"] == "new":
        acts = (f"<form method=post action='/find/{vid}/clip'><button class=yes>Clip this</button></form>"
                f"<form method=post action='/find/{vid}/dismiss'><button class=no>Dismiss</button></form>")
    elif f["status"] == "dismissed":
        acts = f"<form method=post action='/find/{vid}/restore'><button>Bring back</button></form>"
    else:
        acts = "<span class='pill done'>Sent to Clip Studio</span>"
    return f"""<div class="find"><a href="{e(f['url'])}" target="_blank" rel="noopener"><img loading="lazy" src="{e(f['thumb'])}" alt=""></a>
<div style="display:grid;gap:6px"><div><span class="score">{f['score']}</span> · <b>{e(f['title'])}</b></div>
<div class="muted">{e(f['channel'])} · {f['views']:,} views</div><div class="muted">{e(f['reason'] or '')}</div>
<div class="row" style="align-items:center">{badge}<a class="btn" href="{e(f['url'])}" target="_blank" rel="noopener">Watch</a>{acts}</div></div></div>"""


@app.get("/trending", response_class=HTMLResponse)
def trending(show: str = "new", msg: str = ""):
    s = scout.load_settings()
    st = scout.state
    status = show if show in ("new", "sent", "dismissed") else "new"
    finds = store.finds(status)
    camp = [f for f in finds if f["campaign"]]
    other = [f for f in finds if not f["campaign"]]
    has_key = bool(scout.youtube_key())
    tabs = "".join(f'<a class="btn" style="{"border-color:var(--lamp)" if k == status else ""}" href="/trending?show={k}">{t}</a>'
                   for k, t in (("new", "New"), ("sent", "Sent to clip"), ("dismissed", "Dismissed")))
    cats = "".join(f'<label style="display:flex;gap:6px;align-items:center;color:var(--ink)"><input type=checkbox name=categories value="{k}" '
                   f'{"checked" if k in s["categories"] else ""}>{n}</label>' for k, n in scout.CATEGORIES.items())
    keynote = ("<span class=done>YouTube key saved ✓</span>" if has_key else
               "<span class=running>No YouTube key yet: using basic search. A free key gives upload times, likes and trending lists.</span>")
    banner = f"<p class=done>{e(msg)}</p>" if msg else ""
    section = lambda title, rows, empty: (f"<section class=panel><h2>{title}</h2>"
                                          + ("".join(find_row(f) for f in rows) or f"<p class=muted>{empty}</p>") + "</section>")
    body = f"""<section class="panel"><h1>Trend Scout</h1>
<p class="muted">Finds long videos that are taking off right now and scores how clippable they are (0–100). Tap <b>Clip this</b> to send one to the clipping queue.</p>{banner}
<p class="muted">Last run: {_ago(st['last_run'])}{' (running now…)' if st['running'] else ''}. {e(st['last_result'])}</p>
<div class="row"><form method="post" action="/trending/run"><button class="go">{'Running…' if st['running'] else 'Run scout now'}</button></form>{tabs}</div>
<details style="margin-top:12px"><summary>Scout settings</summary>
<form class="form" method="post" action="/trending/settings" style="margin-top:12px">
 <label class="wide">Campaign channels (you're allowed to clip these). One per line: @handle | campaign name | watermark | #tag | clips
 <textarea name="channels" placeholder="@moneymindsetshow | Money Mindset | @moneymindsetshow | #moneymindsetclips | 5">{e(scout.channels_text(s['channels']))}</textarea></label>
 <label class="wide">Search words (one per line)<textarea name="keywords">{e(chr(10).join(s['keywords']))}</textarea></label>
 <div class="wide"><div class="muted" style="margin-bottom:6px">Trending lists to check</div><div class="row">{cats}</div></div>
 <label>Shortest video (minutes)<input name="min_minutes" type="number" min="1" max="600" value="{s['min_minutes']}"></label>
 <label>Newest only: uploaded in the last (hours)<input name="max_age_hours" type="number" min="6" max="720" value="{s['max_age_hours']}"></label>
 <label>Run every (hours, 0 = only when I tap Run)<input name="every_hours" type="number" min="0" max="168" value="{s['every_hours']}"></label>
 <label>Auto-send top campaign finds per run (0 = I choose)<input name="auto_send" type="number" min="0" max="10" value="{s['auto_send']}"></label>
 <label>Country code<input name="region" maxlength="2" value="{e(s['region'])}"></label>
 <label>Language code<input name="language" maxlength="5" value="{e(s['language'])}"></label>
 <label style="display:flex;gap:6px;align-items:center;color:var(--ink)"><input type="checkbox" name="use_ai" value="1" {"checked" if s['use_ai'] else ""}>Let the AI rate the top finds</label>
 <label class="wide">YouTube Data API key (free from console.cloud.google.com). Leave empty to keep the saved one.
 <input name="youtube_key" placeholder="AIza…" autocomplete="off" autocapitalize="off" spellcheck="false"></label>
 <div class="wide muted">{keynote}</div>
 <div class="wide"><button class="go">Save settings</button></div>
</form></details></section>
{section("From your campaign channels", camp, "Nothing here yet. Add your campaign channels in Scout settings.")}
{section("Trending elsewhere", other, "Nothing yet. Tap Run scout now.")}
<p class="muted">Trending videos from other creators are for spotting opportunities. Clip them only if the creator or a campaign allows it, or you risk copyright strikes.</p>"""
    return page("Trending", body, "trending", refresh=st["running"])


@app.post("/trending/run")
def trending_run():
    started = scout.run_in_background(store, clip_find)
    from urllib.parse import quote
    msg = "Scout started. Results show up here in a minute or two." if started else "The scout is already running."
    return RedirectResponse(f"/trending?msg={quote(msg)}", status_code=303)


@app.post("/trending/settings")
def trending_settings(channels: str = Form(""), keywords: str = Form(""), categories: list[str] = Form([]),
                      min_minutes: int = Form(20), max_age_hours: int = Form(72), every_hours: int = Form(6),
                      auto_send: int = Form(0), region: str = Form("US"), language: str = Form("en"),
                      use_ai: str = Form(""), youtube_key: str = Form("")):
    from urllib.parse import quote
    from . import ai
    s = scout.load_settings()
    s.update(channels=scout.parse_channels(channels),
             keywords=[k.strip() for k in keywords.splitlines() if k.strip()][:10],
             categories=[c for c in categories if c in scout.CATEGORIES],
             min_minutes=max(1, min_minutes), max_age_hours=max(6, max_age_hours), every_hours=max(0, every_hours),
             auto_send=max(0, min(10, auto_send)), region=(region.strip().upper() or "US")[:2],
             language=(language.strip().lower() or "en")[:5], use_ai=bool(use_ai))
    scout.save_settings(s)
    msg = "Settings saved."
    key = ai.clean(youtube_key)
    if key:
        if key.startswith("AIza"):
            ai.save_key("YOUTUBE_API_KEY", key)
            msg += " YouTube key saved."
        else:
            msg = "Settings saved, but that doesn't look like a YouTube API key (it should start with AIza). The key was not saved."
    return RedirectResponse(f"/trending?msg={quote(msg)}", status_code=303)


@app.post("/find/{video_id}/{action}")
def find_action(video_id: str, action: str, request: Request):
    api_find_action(video_id, action)
    back = request.headers.get("referer") or "/trending"
    return RedirectResponse(re.sub(r"[?&]msg=[^&]*", "", back), status_code=303)


@app.post("/job/{job_id}/retry")
def retry(job_id: int):
    store.update_job(job_id, status="queued", step="Waiting in line", error="")
    return RedirectResponse("/", status_code=303)


def clip_card(c, actions):
    cap_id = f"cap{c['id']}"
    text = f"{c['caption']}\n\n{c['hashtags']}".strip()
    buttons = "".join(
        f'<form method="post" action="/clip/{c["id"]}/{a}"><button class="{cls}">{label}</button></form>'
        for a, label, cls in actions)
    return f"""<article class="card"><video controls preload="none" playsinline poster="/files/{e(c['thumb'])}" src="/files/{e(c['file'])}"></video>
<div class="body"><b>{e(c['title'])}</b><div class="muted">{e(c['campaign'] or c['job_title'] or '')} · {c['end'] - c['start']:.0f}s · score {c['score']}/100</div>
<div class="muted">{e(c['hook'])}</div><textarea id="{cap_id}" readonly>{e(text)}</textarea>
<div class="row"><button type="button" onclick="copyText('{cap_id}',this)">Copy caption</button><a class="btn" href="/files/{e(c['file'])}" download>Download</a></div>
<div class="row">{buttons}</div></div></article>"""


@app.get("/review", response_class=HTMLResponse)
def review():
    clips = store.clips("pending")
    cards = "".join(clip_card(c, [("approve", "Approve", "yes"), ("reject", "Reject", "no")]) for c in clips)
    body = f"""<h1>Review clips</h1><p class="muted">Nothing is posted until you approve it. Best-scoring clips are first.</p>
{f'<div class="grid">{cards}</div>' if cards else '<div class="empty">No clips waiting. Add a video and they will show up here.</div>'}"""
    return page("Review", body, "review")


@app.get("/approved", response_class=HTMLResponse)
def approved():
    ready = store.clips("approved")
    posted = store.clips("posted")[:12]
    cards = "".join(clip_card(c, [("posted", "Mark as posted", "yes"), ("pending", "Send back to review", "")]) for c in ready)
    done = "".join(f"<tr><td>{e(c['title'])}</td><td class=muted>{e(c['campaign'] or '')}</td></tr>" for c in posted)
    body = f"""<h1>Approved: ready to post</h1>
<p class="muted">Download each clip, post it from the TikTok, YouTube or Instagram app with the copied caption, then tap Mark as posted.</p>
{f'<div class="grid">{cards}</div>' if cards else '<div class="empty">No approved clips yet.</div>'}
{f'<section class="panel"><h2>Recently posted</h2><table>{done}</table></section>' if done else ''}"""
    return page("Approved", body, "approved")


@app.post("/clip/{clip_id}/{action}")
def clip_action(clip_id: int, action: str, request: Request):
    api_clip_action(clip_id, action)
    back = request.headers.get("referer") or "/review"
    return RedirectResponse(back, status_code=303)


@app.get("/api/test-keys")
def api_test_keys():
    from . import ai
    return ai.test_all()


KEY_FIELDS = [("GEMINI_API_KEY", "Gemini", ("AQ.", "AIza"), "free · aistudio.google.com"),
              ("GROQ_API_KEY", "Groq", "gsk_", "free · console.groq.com"),
              ("ANTHROPIC_API_KEY", "Claude", "sk-ant-", "paid · console.anthropic.com"),
              ("OPENAI_API_KEY", "OpenAI", "sk-", "paid · platform.openai.com")]


def _mask(k):
    return f"{k[:6]}…{k[-4:]} ({len(k)} characters)" if k else "nothing saved"


@app.get("/keys", response_class=HTMLResponse)
def keys_page(msg: str = ""):
    from . import ai
    results = {r["provider"]: r for r in ai.test_all()}
    icon = {"working": "<span class=done>✓ Working</span>", "error": "<span class=failed>✗ Problem</span>",
            "not set": "<span class=muted>Not set</span>", "busy": "<span class=running>⏳ Busy</span>"}
    rows = ""
    for env, name, pre, where in KEY_FIELDS:
        r = results[name]
        rows += f"""<tr><td><b>{name}</b><div class=muted>{where}</div></td><td>{icon[r['status']]}</td>
<td><div class=muted>Saved: {e(_mask(ai._key(env)))}</div><div class=muted>{e(r['detail'])}</div>
<form method="post" action="/keys" class="row" style="margin-top:6px"><input type="hidden" name="env" value="{env}">
<input name="value" placeholder="Paste key starting with {pre if isinstance(pre, str) else pre[0]}" autocomplete="off" autocapitalize="off" spellcheck="false" style="flex:1;min-width:180px">
<button class="go">Save</button></form></td></tr>"""
    ok = any(r["status"] in ("working", "busy") for r in results.values())
    note = ("<p class=done>You're set: the AI editor will use the working key(s), with automatic backup.</p>" if ok
            else "<p class=failed>No working AI key yet. Clips will still be made with the basic pick.</p>")
    banner = f"<p class={'failed' if msg.startswith('That') else 'done'}>{e(msg)}</p>" if msg else ""
    body = f"""<section class="panel"><h1>AI keys</h1>
<p class="muted">Paste a key and tap Save. It is tested right away. To remove a key, save an empty box.</p>{banner}
<table><tr><th>Provider</th><th>Status</th><th>Key</th></tr>{rows}</table>{note}
<p><a class="btn" href="/keys">Test again</a></p></section>"""
    return page("AI keys", body, "keys")


@app.post("/keys")
def keys_save(env: str = Form(...), value: str = Form("")):
    from urllib.parse import quote
    from . import ai
    field = next((f for f in KEY_FIELDS if f[0] == env), None)
    if not field:
        raise HTTPException(400, "Unknown key")
    key = ai.clean(value)
    _, name, pre, _ = field
    if key and not key.startswith(pre):
        hint = next((f" It looks like a {n} key: paste it in the {n} row." for _, n, p, _ in KEY_FIELDS
                     if key.startswith(p) and p != "sk-"), "")
        want = pre if isinstance(pre, str) else " or ".join(pre)
        msg = f"That doesn't look like a {name} key (it should start with {want}).{hint} Nothing was saved."
    else:
        ai.save_key(env, key)
        msg = f"{name} key {'saved' if key else 'removed'}."
    return RedirectResponse(f"/keys?msg={quote(msg)}", status_code=303)


@app.get("/cookies", response_class=HTMLResponse)
def cookies_page(msg: str = "", bad: int = 0):
    st = cookies.status()
    if st["saved"]:
        exp = (f" Sign-in cookies expire {time.strftime('%b %d, %Y', time.localtime(st['expires']))}."
               if st.get("expires") else "")
        now = (f"<p class=failed>⚠ {e(st['problem'])}</p>" if st["problem"] else
               f"<p class=done>✓ Cookies saved {_ago(st['when'])} ({st['count']} YouTube cookies).{exp}</p>")
        now += '<form method="post" action="/cookies/remove"><button class="no">Remove cookies</button></form>'
    else:
        now = "<p class=muted>No cookies saved. Downloads from YouTube may get blocked.</p>"
    banner = f"<p class={'failed' if bad else 'done'}>{e(msg)}</p>" if msg else ""
    body = f"""<section class="panel"><h1>YouTube cookies</h1>
<p class="muted">YouTube often blocks downloads from servers with "Sign in to confirm you're not a bot".
Cookies from a signed-in browser let the server download like you do.</p>{banner}{now}</section>
<section class="panel"><h2>Upload cookies</h2>
<form class="form" method="post" action="/cookies" enctype="multipart/form-data">
 <label class="wide">cookies.txt file<input name="file" type="file" accept=".txt,text/plain"></label>
 <label class="wide">…or paste the file's text<textarea name="text" placeholder="# Netscape HTTP Cookie File"></textarea></label>
 <div class="wide"><button class="go">Save cookies</button></div>
</form></section>
<section class="panel"><h2>How to get them</h2>
<ol>
<li>Use a <b>spare Google account</b>, not your main one. YouTube can flag accounts used for server downloads.</li>
<li>In a browser that supports extensions, install <b>Get cookies.txt LOCALLY</b>: Chrome or Firefox on a computer, or Firefox on an Android tablet. (On an iPad, use any computer for this step.)</li>
<li>Open <b>youtube.com</b>, sign in with the spare account, and play any video for a few seconds.</li>
<li>Click the extension, choose <b>Export</b> for this site, then upload the file here.</li>
<li>Afterwards, just close the tab. Don't sign out of YouTube in that browser: signing out cancels the cookies.</li>
</ol>
<p class="muted">Cookies usually last weeks to months. If downloads get blocked again, upload fresh ones.</p></section>"""
    return page("Cookies", body, "cookies")


@app.post("/cookies")
async def cookies_save(text: str = Form(""), file: UploadFile | None = File(None)):
    from urllib.parse import quote
    raw = text
    if file is not None and file.filename:
        raw = (await file.read(2_000_000)).decode("utf-8", errors="ignore")
    ok, msg = cookies.save(raw)
    if ok:  # give blocked jobs another go automatically
        n = store.retry_blocked()
        if n:
            msg = msg.replace("Tap Retry on any blocked job.", f"{n} blocked job{'s' if n > 1 else ''} restarted.")
    return RedirectResponse(f"/cookies?msg={quote(msg)}&bad={0 if ok else 1}", status_code=303)


@app.post("/cookies/remove")
def cookies_remove():
    cookies.remove()
    return RedirectResponse("/cookies?msg=Cookies%20removed.", status_code=303)


@app.get("/api/cookies")
def api_cookies():
    return cookies.status()


@app.get("/health")
def health():
    return {"ok": True}
