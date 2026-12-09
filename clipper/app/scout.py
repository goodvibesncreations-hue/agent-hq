"""Trend Scout: finds long videos that are taking off right now and are worth clipping.

Where it looks (each run):
  1. Your campaign channels   - their newest uploads (you have permission to clip these)
  2. Your search words        - long videos from the last few days, most viewed first
  3. YouTube's trending lists - the "most popular" chart for the categories you pick

How it scores (0-100), best first:
  views per hour since upload (the main signal), likes + comments per view, length that suits
  clipping (20 min to 3 h is best), how fresh it is, and talk-heavy titles (podcast, interview...).
  If an AI key is set, the AI also rates the top finds for clip potential and writes a one-line why.

With a YouTube Data API key (free, console.cloud.google.com) it uses the official API, which
gives upload times and like counts. Without one it falls back to a basic yt-dlp search.
A run with 4 search words costs about 450 of the API's 10,000 free daily units.
"""
import json
import math
import os
import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

import httpx

from . import ai

API = "https://www.googleapis.com/youtube/v3"
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "scout.json")
TALK_WORDS = re.compile(r"\b(podcast|interview|episode|ep\.?\s?\d+|full (show|stream|episode)|live|stream|vod|"
                        r"debate|q&a|reacts?|reaction|talks?|story|storytime|panel|show)\b", re.I)

CATEGORIES = {"22": "People & Blogs", "24": "Entertainment", "20": "Gaming", "23": "Comedy", "25": "News & Politics",
              "26": "How-to & Style", "27": "Education", "28": "Science & Tech", "17": "Sports", "10": "Music"}

DEFAULTS = {
    "keywords": ["podcast", "interview", "stream highlights", "debate"],
    "categories": ["22", "24", "20"],
    "channels": [],            # [{"channel": "@handle", "campaign": "", "watermark": "", "tag": "", "clips": 5}]
    "region": "US",
    "language": "en",
    "min_minutes": 20,
    "max_age_hours": 72,
    "every_hours": 6,
    "auto_send": 0,            # send this many top campaign-channel finds to Clip Studio each run (0 = you choose)
    "use_ai": True,
}

_run_lock = threading.Lock()
state = {"running": False, "last_run": 0.0, "last_result": "Not run yet.", "resolved": {}}


# ---------------- settings ----------------

def load_settings() -> dict:
    try:
        with open(SETTINGS_FILE) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    out = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}
    if not state.get("loaded"):  # restore the last run's info once, after a restart
        state["loaded"] = True
        for k in ("last_run", "last_result", "resolved"):
            if k in saved:
                state[k] = saved[k]
    return out


def save_settings(s: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    data = {**{k: s.get(k, v) for k, v in DEFAULTS.items()},
            "last_run": state["last_run"], "last_result": state["last_result"], "resolved": state["resolved"]}
    with open(SETTINGS_FILE, "w") as f:
        json.dump(data, f, indent=1)


def parse_channels(text: str) -> list[dict]:
    """One channel per line:  @handle | Campaign name | watermark | #tag | clips"""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if not parts[0]:
            continue
        parts += [""] * (5 - len(parts))
        clips = int(parts[4]) if parts[4].isdigit() else 5
        out.append({"channel": parts[0], "campaign": parts[1], "watermark": parts[2], "tag": parts[3],
                    "clips": max(1, min(15, clips))})
    return out


def channels_text(channels: list[dict]) -> str:
    lines = []
    for c in channels:
        parts = [c["channel"], c.get("campaign", ""), c.get("watermark", ""), c.get("tag", ""),
                 str(c.get("clips", 5))]
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def youtube_key() -> str:
    return ai._key("YOUTUBE_API_KEY")


# ---------------- YouTube Data API ----------------

class ApiError(RuntimeError):
    pass


def _get(path: str, **params) -> dict:
    params["key"] = youtube_key()
    r = httpx.get(f"{API}/{path}", params=params, timeout=30)
    if r.status_code != 200:
        try:
            err = r.json()["error"]
            reason = (err.get("errors") or [{}])[0].get("reason", "")
            msg = err.get("message", "")
        except Exception:
            reason, msg = "", r.text[:200]
        if reason in ("quotaExceeded", "dailyLimitExceeded"):
            raise ApiError("The YouTube key is out of free units for today. It resets at midnight Pacific time.")
        if r.status_code in (400, 403) and ("key" in msg.lower() or reason in ("keyInvalid", "forbidden", "accessNotConfigured")):
            raise ApiError(f"YouTube rejected the key: {msg[:160]} (Check the key, and that 'YouTube Data API v3' is enabled for it.)")
        raise ApiError(f"YouTube API error {r.status_code}: {msg[:200]}")
    return r.json()


def _iso_minutes(d: str) -> float:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0.0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 1440 + h * 60 + mi + s / 60


def _channel_uploads(ref: str) -> tuple[str, str, str]:
    """'@handle', a channel URL or a UC... id -> (channel id, channel title, uploads playlist id)."""
    ref = ref.strip()
    if ref in state["resolved"]:
        return tuple(state["resolved"][ref])
    m = re.search(r"(UC[\w-]{22})", ref)
    h = re.search(r"@([\w.\-]+)", ref)
    if m:
        data = _get("channels", part="snippet,contentDetails", id=m.group(1))
    elif h:
        data = _get("channels", part="snippet,contentDetails", forHandle="@" + h.group(1))
    else:
        data = _get("channels", part="snippet,contentDetails", forHandle="@" + ref.lstrip("@"))
    items = data.get("items") or []
    if not items:
        raise ApiError(f"Couldn't find the channel '{ref}'. Use its @handle or its channel link.")
    it = items[0]
    out = (it["id"], it["snippet"]["title"], it["contentDetails"]["relatedPlaylists"]["uploads"])
    state["resolved"][ref] = list(out)
    return out


def _video_details(ids: list[str]) -> list[dict]:
    out = []
    for i in range(0, len(ids), 50):
        data = _get("videos", part="snippet,contentDetails,statistics", id=",".join(ids[i:i + 50]), maxResults=50)
        out += [_from_api(v) for v in data.get("items", [])]
    return [v for v in out if v]


def _from_api(v: dict) -> dict | None:
    sn, st = v.get("snippet", {}), v.get("statistics", {})
    if sn.get("liveBroadcastContent") in ("live", "upcoming"):
        return None  # still live: clip it once the VOD is up
    return {
        "video_id": v["id"], "url": f"https://www.youtube.com/watch?v={v['id']}",
        "title": sn.get("title", ""), "channel": sn.get("channelTitle", ""), "channel_id": sn.get("channelId", ""),
        "published": datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00")).timestamp() if sn.get("publishedAt") else None,
        "minutes": _iso_minutes(v.get("contentDetails", {}).get("duration", "")),
        "views": int(st.get("viewCount", 0) or 0), "likes": int(st.get("likeCount", 0) or 0),
        "comments": int(st.get("commentCount", 0) or 0),
        "thumb": f"https://i.ytimg.com/vi/{v['id']}/mqdefault.jpg",
    }


def _search_api(s: dict, log: list) -> tuple[list[str], dict]:
    """Returns (video ids, {channel id: campaign settings}). Every call is guarded so one bad
    search word or channel doesn't stop the run."""
    ids, campaign_of = [], {}
    after = (datetime.now(timezone.utc) - timedelta(hours=s["max_age_hours"])).strftime("%Y-%m-%dT%H:%M:%SZ")

    for c in s["channels"]:
        try:
            cid, title, uploads = _channel_uploads(c["channel"])
            campaign_of[cid] = {**c, "campaign": c.get("campaign") or title}
            items = _get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=10).get("items", [])
            ids += [i["contentDetails"]["videoId"] for i in items]
        except ApiError as e:
            if "out of free units" in str(e) or "rejected the key" in str(e):
                raise
            log.append(str(e))

    for kw in s["keywords"]:
        try:
            data = _get("search", part="id", q=kw, type="video", order="viewCount", publishedAfter=after,
                        videoDuration="long" if s["min_minutes"] >= 20 else "any", maxResults=25,
                        regionCode=s["region"], relevanceLanguage=s["language"])
            ids += [i["id"]["videoId"] for i in data.get("items", []) if i.get("id", {}).get("videoId")]
        except ApiError as e:
            if "out of free units" in str(e) or "rejected the key" in str(e):
                raise
            log.append(f"Search '{kw}': {e}")

    for cat in s["categories"]:
        try:
            data = _get("videos", part="id", chart="mostPopular", regionCode=s["region"],
                        videoCategoryId=cat, maxResults=50)
            ids += [i["id"] for i in data.get("items", [])]
        except ApiError as e:
            if "out of free units" in str(e) or "rejected the key" in str(e):
                raise
            log.append(f"Trending {CATEGORIES.get(cat, cat)}: not available in {s['region']}")
    return list(dict.fromkeys(ids)), campaign_of


# ---------------- no-key fallback (yt-dlp) ----------------

def _search_ytdlp(s: dict, log: list) -> tuple[list[dict], dict]:
    import yt_dlp

    from . import cookies as ck

    opts = {"quiet": True, "extract_flat": True, "skip_download": True, "playlistend": 15}
    if ck.PATH.exists():
        opts["cookiefile"] = str(ck.PATH)
    vids, campaign_of = [], {}
    targets = [(f"ytsearchdate20:{kw}", None) for kw in s["keywords"]]
    for c in s["channels"]:
        ref = c["channel"].strip()
        url = ref if ref.startswith("http") else (f"https://www.youtube.com/channel/{ref}" if ref.startswith("UC")
                                                  else f"https://www.youtube.com/@{ref.lstrip('@')}")
        targets.append((url.rstrip("/") + "/videos", c))
    with yt_dlp.YoutubeDL(opts) as ydl:
        for target, camp in targets:
            try:
                info = ydl.extract_info(target, download=False)
            except Exception as e:
                if ck.is_block(str(e)):
                    log.append("YouTube blocked the basic search. Add a YouTube API key (or cookies) to fix this")
                    break
                log.append(f"{target}: {str(e)[:120]}")
                continue
            for en in info.get("entries") or []:
                if not en or not en.get("id") or en.get("live_status") in ("is_live", "is_upcoming"):
                    continue
                cid = en.get("channel_id") or info.get("channel_id") or ""
                if camp:
                    campaign_of[cid] = {**camp, "campaign": camp.get("campaign") or info.get("channel") or ""}
                ts = en.get("timestamp") or en.get("release_timestamp")
                vids.append({
                    "video_id": en["id"], "url": f"https://www.youtube.com/watch?v={en['id']}",
                    "title": en.get("title") or "", "channel": en.get("channel") or info.get("channel") or "",
                    "channel_id": cid, "published": float(ts) if ts else None,
                    "minutes": (en.get("duration") or 0) / 60, "views": int(en.get("view_count") or 0),
                    "likes": 0, "comments": 0, "thumb": f"https://i.ytimg.com/vi/{en['id']}/mqdefault.jpg",
                })
    return vids, campaign_of


# ---------------- scoring ----------------

def _clamp(x):
    return max(0.0, min(100.0, x))


def rule_score(v: dict, now: float | None = None) -> tuple[int, float]:
    """Returns (score 0-100, views per hour)."""
    now = now or time.time()
    age_h = max(1.0, (now - v["published"]) / 3600) if v.get("published") else None
    vph = v["views"] / age_h if age_h else v["views"] / 48   # unknown age: assume ~2 days
    velocity = _clamp(math.log10(vph + 1) / math.log10(50_000) * 100)     # 50K views/hour = 100
    eng = (v["likes"] + 2 * v["comments"]) / v["views"] if v["views"] and v["likes"] else None
    engagement = _clamp(eng / 0.06 * 100) if eng is not None else 50
    m = v["minutes"]
    length = 100 if 20 <= m <= 180 else 75 if m > 180 else 60 if m >= 8 else 10
    fresh = 50 if age_h is None else 100 if age_h <= 24 else 75 if age_h <= 72 else 40
    talk = 100 if TALK_WORDS.search(v["title"]) else 40
    score = 0.45 * velocity + 0.2 * engagement + 0.15 * length + 0.1 * fresh + 0.1 * talk
    return round(score), vph


def _short(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}K" if n >= 1e3 else f"{n:.0f}"


def _length(m: float) -> str:
    return f"{int(m // 60)}h {int(m % 60)}m" if m >= 60 else f"{m:.0f} min"


def rule_reason(v: dict, vph: float) -> str:
    bits = [f"{_short(vph)} views/hour", _length(v["minutes"])]
    if v.get("published"):
        h = (time.time() - v["published"]) / 3600
        bits.append(f"{h:.0f}h old" if h < 48 else f"{h / 24:.0f} days old")
    return " · ".join(bits)


AI_PROMPT = """You help a video clipper pick which long videos to cut into viral 15-60 second vertical clips
for TikTok, YouTube Shorts and Instagram Reels. Rate each video's clip potential from 0 to 100:
strong opinions, stories, conflict, surprising facts, famous guests and funny moments score high;
music, slow tutorials, sports broadcasts and videos that are mostly visuals with little talk score low.

Videos:
{items}

Reply with JSON only: {{"items": [{{"id": "<id>", "score": <0-100>, "why": "<one short sentence on the best clip angle>"}}]}}"""


def ai_rate(finds: list[dict]) -> tuple[dict, str]:
    """{video id: (score, why)} from whichever AI key works, or ({}, '') without one."""
    if not finds or not ai.configured():
        return {}, ""
    items = "\n".join(f'- id {f["video_id"]}: "{f["title"]}" by {f["channel"]}, {_length(f["minutes"])}, '
                      f'{_short(f["views"])} views' for f in finds)
    try:
        text, who = ai.ask(AI_PROMPT.format(items=items))
        m = re.search(r"\{.*\}", text, re.S)
        rows = json.loads(m.group(0)).get("items", []) if m else []
        out = {}
        for r in rows:
            try:
                out[str(r["id"])] = (int(_clamp(float(r.get("score", 0)))), str(r.get("why", ""))[:200])
            except (KeyError, TypeError, ValueError):
                continue
        return out, who
    except Exception as e:
        print("Trend Scout AI rating failed:", e)
        return {}, ""


# ---------------- a run ----------------

def run(store, add_job=None) -> str:
    """One scout run. Saves finds to the store and returns a one-line summary."""
    if not _run_lock.acquire(blocking=False):
        return "Already running."
    state["running"] = True
    try:
        s = load_settings()
        store.prune_finds()
        log: list[str] = []
        if youtube_key():
            ids, campaign_of = _search_api(s, log)
            vids = _video_details(ids)
            how = "YouTube API"
        else:
            vids, campaign_of = _search_ytdlp(s, log)
            how = "basic search (add a YouTube key for better results)"

        cutoff = time.time() - s["max_age_hours"] * 3600
        keep = []
        for v in vids:
            camp = campaign_of.get(v["channel_id"])
            if v["minutes"] < s["min_minutes"]:
                continue
            if not camp and v.get("published") and v["published"] < cutoff:
                continue  # campaign uploads are fine at any age; trending ones must be fresh
            v["score"], vph = rule_score(v)
            v["reason"] = rule_reason(v, vph)
            v["campaign"] = json.dumps(camp) if camp else ""
            keep.append(v)
        keep = list({v["video_id"]: v for v in keep}.values())
        keep.sort(key=lambda v: v["score"], reverse=True)

        who = ""
        if s["use_ai"]:
            fresh = [v for v in keep if not store.find_known(v["video_id"])][:15]
            rated, who = ai_rate(fresh)
            for v in keep:
                if v["video_id"] in rated:
                    a, why = rated[v["video_id"]]
                    v["score"] = round(0.6 * v["score"] + 0.4 * a)
                    v["reason"] = (why + " · " if why else "") + v["reason"]

        new = sum(store.save_find(v) for v in keep)
        sent = 0
        if s["auto_send"] and add_job:
            for f in store.finds(status="new", campaign_only=True)[: s["auto_send"]]:
                if f["score"] >= 50 and add_job(f):
                    sent += 1

        msg = f"Checked {len(vids)} videos with {how}: {len(keep)} fit, {new} new"
        if who:
            msg += f", rated by {who}"
        if sent:
            msg += f", {sent} sent to Clip Studio"
        msg += "."
        if log:
            msg += " Notes: " + "; ".join(log[:4])
        return _finish(msg)
    except Exception as e:
        traceback.print_exc()
        return _finish(f"Scout run failed: {e}")
    finally:
        state["running"] = False
        _run_lock.release()


def _finish(msg: str) -> str:
    state["last_run"] = time.time()
    state["last_result"] = msg
    save_settings(load_settings())
    return msg


def run_in_background(store, add_job=None) -> bool:
    if state["running"]:
        return False
    threading.Thread(target=run, args=(store, add_job), daemon=True).start()
    return True


def loop(store, add_job=None):
    """Runs the scout every `every_hours` (0 = only when you tap Run now)."""
    load_settings()
    time.sleep(20)
    while True:
        try:
            s = load_settings()
            if s["every_hours"] and time.time() - state["last_run"] >= s["every_hours"] * 3600:
                run(store, add_job)
        except Exception:
            traceback.print_exc()
        time.sleep(60)
