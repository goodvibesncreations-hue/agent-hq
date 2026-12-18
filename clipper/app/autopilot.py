"""Autopilot: runs Clip Studio hands-free.

Every few hours it:
  1. Watches your campaign sources (Twitch / Kick / YouTube channels, or a campaign's Google Drive
     folder) for new videos and streams.
  2. Queues them for clipping. Long streams are cut into sections (e.g. 45 min each), spread across
     the stream, so a 6-hour VOD doesn't take all day.
  3. Auto-approves clips that score at or above your threshold (the rest wait on the Review page).
  4. Posts approved clips through Upload-Post (upload-post.com) on a schedule: a few a day, spaced out.

Settings live in /data/autopilot.json and are edited on the Autopilot page.
"""
import json
import os
import re
import threading
import time
import traceback

import httpx

from . import ai

DATA_DIR = os.environ.get("DATA_DIR", "/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "autopilot.json")
UPLOAD_POST = "https://api.upload-post.com/api/upload"

DEFAULTS = {
    "sources": [],          # [{"url", "campaign", "watermark", "tag", "clips", "rules"}]
    "every_hours": 2,       # how often to check sources (0 = only when you tap Check now)
    "chunk_minutes": 45,    # long streams are clipped in sections this long
    "max_chunks": 4,        # sections per stream, spread across it
    "backfill": 1,          # on a new source, also clip this many of its latest videos
    "auto_approve": 80,     # clips scoring at least this are approved automatically (0 = off)
    "autopost": False,      # post approved clips automatically
    "platforms": ["youtube"],
    "upload_user": "",      # the Upload-Post profile name your accounts are connected to
    "posts_per_day": 3,
    "gap_hours": 3,         # at least this long between posts
}
PLATFORMS = {"youtube": "YouTube Shorts", "tiktok": "TikTok (Upload-Post paid plan)", "instagram": "Instagram Reels"}

_lock = threading.Lock()
state = {"running": False, "last_run": 0.0, "last_result": "Not run yet.", "post_note": "", "post_pause_until": 0.0}


# ---------------- settings ----------------

def load() -> dict:
    try:
        with open(SETTINGS_FILE) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    if not state.get("loaded"):
        state["loaded"] = True
        for k in ("last_run", "last_result", "post_note"):
            if k in saved:
                state[k] = saved[k]
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save(s: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    data = {**{k: s.get(k, v) for k, v in DEFAULTS.items()},
            "last_run": state["last_run"], "last_result": state["last_result"], "post_note": state["post_note"]}
    with open(SETTINGS_FILE, "w") as f:
        json.dump(data, f, indent=1)


def parse_sources(text: str) -> list[dict]:
    """One per line:  link | campaign name | watermark | #tag | clips per section | rules"""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if not parts[0]:
            continue
        parts += [""] * (6 - len(parts))
        clips = int(parts[4]) if parts[4].isdigit() else 3
        out.append({"url": normalize(parts[0]), "campaign": parts[1], "watermark": parts[2], "tag": parts[3],
                    "clips": max(1, min(10, clips)), "rules": parts[5]})
    return out


def sources_text(sources: list[dict]) -> str:
    return "\n".join(" | ".join([s["url"], s.get("campaign", ""), s.get("watermark", ""), s.get("tag", ""),
                                 str(s.get("clips", 3)), s.get("rules", "")]).rstrip(" |") for s in sources)


def normalize(url: str) -> str:
    """Point channel links at their list of past videos."""
    u = url.strip().rstrip("/")
    if not u.startswith("http") and u.startswith("@"):
        return f"https://www.youtube.com/{u}/videos"
    m = re.fullmatch(r"https?://(www\.)?twitch\.tv/([\w]+)", u)
    if m:
        return f"https://www.twitch.tv/{m.group(2)}/videos?filter=archives&sort=time"
    if re.fullmatch(r"https?://(www\.)?youtube\.com/(@[\w.\-]+|channel/UC[\w-]+|c/[\w.\-]+)", u):
        return u + "/videos"
    return u


def kind(url: str) -> str:
    if "drive.google.com" in url and "/folders/" in url:
        return "drive"
    return "ytdlp"


# ---------------- watching sources ----------------

def list_entries(src: dict, limit: int = 8) -> list[dict]:
    """Newest videos at a source: [{"id", "url", "title", "seconds"}], newest first."""
    url = src["url"]
    if kind(url) == "drive":
        return _drive_entries(url)
    import yt_dlp

    from . import cookies as ck
    opts = {"quiet": True, "extract_flat": "in_playlist", "skip_download": True, "playlistend": limit}
    if ck.PATH.exists():
        opts["cookiefile"] = str(ck.PATH)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = info.get("entries") or [info]  # a single video link works too
    out = []
    for en in entries:
        if not en or en.get("live_status") in ("is_live", "is_upcoming"):
            continue  # clip streams once they've ended
        link = en.get("webpage_url") or en.get("url") or ""
        if link and not link.startswith("http"):
            link = f"https://www.youtube.com/watch?v={link}"
        if not link:
            continue
        out.append({"id": en.get("id") or link, "url": link, "title": en.get("title") or "",
                    "seconds": float(en.get("duration") or 0)})
    return out[:limit]


def _drive_entries(url: str) -> list[dict]:
    import gdown

    files = gdown.download_folder(url, skip_download=True, quiet=True) or []
    out = []
    for f in files:
        path = getattr(f, "path", "") or ""
        fid = getattr(f, "id", "")
        if fid and re.search(r"\.(mp4|mov|mkv|webm|m4v)$", path, re.I):
            out.append({"id": fid, "url": f"gdrive:{fid}", "title": os.path.splitext(os.path.basename(path))[0],
                        "seconds": 0.0})
    return out


def sections(seconds: float, chunk_min: int, max_chunks: int) -> list[tuple[float, float]]:
    """Split a long video into up to max_chunks sections of chunk_min minutes, spread evenly."""
    chunk = chunk_min * 60
    if not seconds or seconds <= chunk * 1.3:
        return []  # short enough (or unknown length): clip the whole thing
    n_all = int(seconds // chunk)
    n = min(max_chunks, n_all)
    step = n_all / n
    starts = sorted({int(i * step) * chunk for i in range(n)})
    return [(float(s), float(min(seconds, s + chunk))) for s in starts]


def check(store, add_job) -> str:
    """One pass over every source. Returns a summary line."""
    if not _lock.acquire(blocking=False):
        return "Already checking."
    state["running"] = True
    try:
        s = load()
        if not s["sources"]:
            return _finish("No sources yet. Add your campaign channels or Drive folders below.")
        queued, notes = 0, []
        for src in s["sources"]:
            try:
                entries = list_entries(src)
            except Exception as e:
                notes.append(f"{src['campaign'] or src['url']}: {_short_err(e)}")
                continue
            first_time = not store.source_seen_any(src["url"])
            for i, en in enumerate(entries):
                if store.seen(src["url"], en["id"]):
                    continue
                store.mark_seen(src["url"], en["id"])
                if first_time and i >= s["backfill"]:
                    continue  # new source: skip its back catalogue, keep only the latest
                queued += _queue(en, src, s, add_job)
        msg = f"Checked {len(s['sources'])} source{'s' if len(s['sources']) != 1 else ''}: {queued} section{'s' if queued != 1 else ''} queued for clipping."
        if notes:
            msg += " Problems: " + "; ".join(notes[:3])
        return _finish(msg)
    except Exception as e:
        traceback.print_exc()
        return _finish(f"Check failed: {e}")
    finally:
        state["running"] = False
        _lock.release()


def _queue(en: dict, src: dict, s: dict, add_job) -> int:
    settings = {"clips": src.get("clips", 3), "mode": "blur", "watermark": src.get("watermark", ""),
                "tag": src.get("tag", ""), "rules": src.get("rules", ""), "auto": True}
    parts = sections(en["seconds"], s["chunk_minutes"], s["max_chunks"])
    if not parts:
        return 1 if add_job(en["url"], src.get("campaign", ""), settings, en["title"]) else 0
    n = 0
    for a, b in parts:
        label = f"{en['title']} ({_hms(a)}–{_hms(b)})"
        if add_job(f"{en['url']}#t={int(a)}-{int(b)}", src.get("campaign", ""), {**settings, "section": [a, b]}, label):
            n += 1
    return n


def _hms(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def _short_err(e) -> str:
    from . import cookies as ck
    m = str(e)
    if ck.is_block(m):
        return "YouTube blocked the check (add cookies on the Cookies page, or use a Twitch/Kick/Drive source)"
    m = re.sub(r"\x1b\[[0-9;]*m", "", m).replace("ERROR: ", "")
    return m[:140]


def _finish(msg: str) -> str:
    state["last_run"] = time.time()
    state["last_result"] = msg
    save(load())
    return msg


def check_in_background(store, add_job) -> bool:
    if state["running"]:
        return False
    threading.Thread(target=check, args=(store, add_job), daemon=True).start()
    return True


# ---------------- auto-approve ----------------

def should_approve(score: int) -> bool:
    t = load()["auto_approve"]
    return bool(t) and score >= t


# ---------------- posting ----------------

def upload_key() -> str:
    return ai._key("UPLOAD_POST_API_KEY")


def post_clip(clip: dict, video_path: str, s: dict) -> dict:
    """Upload one clip through Upload-Post. Returns {"ok", "note", "links"}."""
    tags = clip.get("hashtags") or ""
    title = clip["title"]
    if "#shorts" not in tags.lower():
        tags = (tags + " #shorts").strip()
    full_title = f"{title} {tags}".strip()
    if len(full_title) > 100:
        full_title = title[:100]
    desc = f"{clip.get('caption', '')}\n\n{tags}".strip()
    data = [("user", s["upload_user"]), ("title", full_title), ("description", desc)]
    data += [("platform[]", p) for p in s["platforms"]]
    with open(video_path, "rb") as f:
        r = httpx.post(UPLOAD_POST, headers={"Authorization": f"Apikey {upload_key()}"}, data=data,
                       files={"video": (os.path.basename(video_path), f, "video/mp4")}, timeout=600)
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:300]}
    ok = r.status_code in (200, 201, 202) and body.get("success", True) is not False
    links = sorted(set(_find_urls(body)))
    note = "Posted" if ok else f"Upload-Post said {r.status_code}: {str(body.get('message') or body.get('error') or body)[:200]}"
    return {"ok": ok, "note": note, "links": links, "response": body}


def _find_urls(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and v.startswith("http") and ("url" in k.lower() or "link" in k.lower()):
                yield v
            else:
                yield from _find_urls(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _find_urls(v)


def ready_to_post(store, s: dict) -> tuple[bool, str]:
    if not s["autopost"]:
        return False, "Auto-posting is off."
    if not upload_key() or not s["upload_user"]:
        return False, "Add your Upload-Post key and profile name to start posting."
    if not s["platforms"]:
        return False, "Pick at least one platform."
    if time.time() < state["post_pause_until"]:
        return False, state["post_note"]
    day = store.posted_since(time.time() - 86400)
    if len(day) >= s["posts_per_day"]:
        return False, f"Posted {len(day)} today (limit {s['posts_per_day']}). Next one after the 24-hour window."
    if day and time.time() - max(c["posted_at"] for c in day) < s["gap_hours"] * 3600:
        wait = s["gap_hours"] * 3600 - (time.time() - max(c["posted_at"] for c in day))
        return False, f"Next post in about {wait / 3600:.1f} h (spacing posts out)."
    return True, ""


def post_next(store, data_dir) -> str:
    s = load()
    ok, why = ready_to_post(store, s)
    if not ok:
        return why
    queue = store.clips("approved")
    if not queue:
        return "Nothing approved to post yet."
    clip = queue[0]  # best score first
    path = os.path.join(data_dir, "jobs", clip["file"])
    if not os.path.exists(path):
        store.set_clip_status(clip["id"], "rejected")
        return f"Clip file missing for '{clip['title']}', skipped."
    res = post_clip(clip, path, s)
    if res["ok"]:
        store.mark_posted(clip["id"], json.dumps({"links": res["links"], "platforms": s["platforms"]}))
        state["post_note"] = f"Posted '{clip['title']}'."
    else:
        state["post_pause_until"] = time.time() + 3600  # don't hammer a failing account
        state["post_note"] = res["note"] + " Trying again in an hour."
    save(s)
    return state["post_note"]


# ---------------- background loop ----------------

def loop(store, add_job, data_dir):
    load()
    time.sleep(30)
    while True:
        try:
            s = load()
            if s["every_hours"] and time.time() - state["last_run"] >= s["every_hours"] * 3600:
                check(store, add_job)
            post_next(store, data_dir)
        except Exception:
            traceback.print_exc()
        time.sleep(300)
