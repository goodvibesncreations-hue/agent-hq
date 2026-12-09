"""YouTube cookies, so server downloads look like your logged-in browser and get past
"Sign in to confirm you're not a bot". Uploaded on Clip Studio's Cookies page."""
import os
import time
from pathlib import Path

PATH = Path(os.environ.get("DATA_DIR", "/data")) / "cookies.txt"
BLOCK_WORDS = ("confirm you're not a bot", "confirm you’re not a bot", "sign in to confirm", "use --cookies",
               "cookies-from-browser", "this helps protect our community", "http error 429")
LOGIN_COOKIES = ("SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO", "SAPISID")


def parse(text: str) -> tuple[list[dict], str]:
    """Read a cookies.txt (Netscape format). Returns (YouTube/Google cookies, problem or '')."""
    text = (text or "").replace("\r\n", "\n").lstrip("﻿")
    if not text.strip():
        return [], "The file is empty."
    if text.lstrip().startswith(("{", "[")):
        return [], ("That's a JSON cookie export. Export in Netscape / cookies.txt format instead "
                    "(the 'Get cookies.txt LOCALLY' extension does this).")
    rows = []
    for line in text.split("\n"):
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, expires, name, value = parts[:7]
        if domain.lstrip(".").endswith(("youtube.com", "google.com")):
            try:
                exp = float(expires or 0)
            except ValueError:
                exp = 0
            rows.append({"domain": domain, "name": name, "value": value, "expires": exp})
    if not rows:
        return [], ("No YouTube cookies found in that file. Open youtube.com while signed in, then export "
                    "the cookies from that tab.")
    if not any(r["name"] in LOGIN_COOKIES for r in rows):
        return rows, "These cookies are from a signed-out YouTube tab. Sign in to YouTube first, then export again."
    return rows, ""


def save(text: str) -> tuple[bool, str]:
    rows, problem = parse(text)
    if not rows or problem:
        return False, problem
    PATH.parent.mkdir(parents=True, exist_ok=True)
    body = text.replace("\r\n", "\n").lstrip("﻿")
    if not body.startswith("# Netscape HTTP Cookie File") and not body.startswith("# HTTP Cookie File"):
        body = "# Netscape HTTP Cookie File\n" + body  # yt-dlp needs this header line
    PATH.write_text(body)
    os.chmod(PATH, 0o600)
    return True, f"Cookies saved ({len(rows)} YouTube cookies). Tap Retry on any blocked job."


def remove() -> None:
    PATH.unlink(missing_ok=True)


def status() -> dict:
    """{'saved': bool, 'when': timestamp, 'count': n, 'expires': soonest login-cookie expiry, 'problem': str}"""
    if not PATH.exists():
        return {"saved": False}
    rows, problem = parse(PATH.read_text(errors="ignore"))
    login = [r["expires"] for r in rows if r["name"] in LOGIN_COOKIES and r["expires"] > 0]
    exp = min(login) if login else 0
    if exp and exp < time.time():
        problem = problem or "These cookies have expired. Export fresh ones."
    return {"saved": True, "when": PATH.stat().st_mtime, "count": len(rows), "expires": exp, "problem": problem}


def is_block(message: str) -> bool:
    m = (message or "").lower()
    return any(w in m for w in BLOCK_WORDS)


def block_message() -> str:
    if PATH.exists():
        return ("YouTube blocked the download even with your cookies, so they have probably expired or been "
                "signed out. Upload fresh cookies on the Cookies page, then tap Retry. (Or upload the video file instead.)")
    return ("YouTube blocked the download (\"confirm you're not a bot\"). Fix: upload your YouTube cookies on the "
            "Cookies page, then tap Retry. (Or upload the video file instead.)")
