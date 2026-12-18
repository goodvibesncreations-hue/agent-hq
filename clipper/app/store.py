"""Tiny SQLite store for jobs (long videos) and clips."""
import json
import sqlite3
import threading
import time
from pathlib import Path

_lock = threading.Lock()


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source TEXT NOT NULL,           -- URL, or 'upload:<filename>'
          title TEXT DEFAULT '',
          campaign TEXT DEFAULT '',
          settings TEXT DEFAULT '{}',     -- clips, mode, watermark, rules
          status TEXT DEFAULT 'queued',   -- queued, running, done, failed
          step TEXT DEFAULT 'Waiting in line',
          error TEXT DEFAULT '',
          created REAL, updated REAL
        );
        CREATE TABLE IF NOT EXISTS clips (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          job_id INTEGER NOT NULL,
          title TEXT, hook TEXT, caption TEXT, hashtags TEXT,
          start REAL, "end" REAL, score INTEGER,
          file TEXT, thumb TEXT,
          status TEXT DEFAULT 'pending',  -- pending, approved, rejected, posted
          created REAL
        );
        CREATE TABLE IF NOT EXISTS finds (   -- Trend Scout: videos worth clipping
          video_id TEXT PRIMARY KEY,
          url TEXT, title TEXT, channel TEXT, channel_id TEXT, thumb TEXT,
          published REAL, minutes REAL, views INTEGER, likes INTEGER, comments INTEGER,
          score INTEGER, reason TEXT,
          campaign TEXT DEFAULT '',       -- JSON of the campaign channel's settings, '' if not one
          status TEXT DEFAULT 'new',      -- new, sent, dismissed
          job_id INTEGER,
          found REAL, updated REAL
        );
        CREATE TABLE IF NOT EXISTS seen (    -- Autopilot: videos already picked up from each source
          source TEXT, entry TEXT, at REAL, PRIMARY KEY (source, entry)
        );
        """)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(clips)")}
        for col, typ in (("posted_at", "REAL"), ("post_info", "TEXT")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE clips ADD COLUMN {col} {typ}")
        self.db.commit()

    def _q(self, sql, args=()):
        with _lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    # jobs
    def add_job(self, source, campaign="", settings=None, title=""):
        now = time.time()
        cur = self._q("INSERT INTO jobs (source,title,campaign,settings,created,updated) VALUES (?,?,?,?,?,?)",
                      (source, title, campaign, json.dumps(settings or {}), now, now))
        return cur.lastrowid

    def job_exists(self, source):
        return self._q("SELECT id FROM jobs WHERE source=? AND status!='failed'", (source,)).fetchone() is not None

    def update_job(self, job_id, **fields):
        fields["updated"] = time.time()
        cols = ",".join(f"{k}=?" for k in fields)
        self._q(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))

    def next_job(self):
        return self._q("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()

    def jobs(self, limit=50):
        return [dict(r) for r in self._q("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]

    def get_job(self, job_id):
        r = self._q("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(r) if r else None

    def retry_blocked(self) -> int:
        cur = self._q("UPDATE jobs SET status='queued', step='Retrying with new cookies', error='' "
                      "WHERE status='failed' AND error LIKE '%Cookies page%'")
        return cur.rowcount

    def reset_running(self):
        self._q("UPDATE jobs SET status='queued', step='Restarted, waiting in line' WHERE status='running'")

    # clips
    def add_clip(self, job_id, c, file, thumb, status="pending"):
        return self._q("INSERT INTO clips (job_id,title,hook,caption,hashtags,start,\"end\",score,file,thumb,status,created) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, c["title"], c["hook"], c["caption"], " ".join(c["hashtags"]),
                 c["start"], c["end"], c["score"], file, thumb, status, time.time())).lastrowid

    def clips(self, status=None, limit=200):
        sql = "SELECT clips.*, jobs.campaign, jobs.title AS job_title FROM clips JOIN jobs ON jobs.id=clips.job_id"
        args = ()
        if status:
            sql += " WHERE clips.status=?"
            args = (status,)
        sql += " ORDER BY clips.score DESC, clips.id DESC LIMIT ?"
        return [dict(r) for r in self._q(sql, (*args, limit)).fetchall()]

    def get_clip(self, clip_id):
        r = self._q("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
        return dict(r) if r else None

    def set_clip_status(self, clip_id, status):
        self._q("UPDATE clips SET status=? WHERE id=?", (status, clip_id))

    def mark_posted(self, clip_id, info: str):
        self._q("UPDATE clips SET status='posted', posted_at=?, post_info=? WHERE id=?", (time.time(), info, clip_id))

    def posted_since(self, ts):
        return [dict(r) for r in self._q("SELECT * FROM clips WHERE posted_at IS NOT NULL AND posted_at>=? "
                                         "ORDER BY posted_at DESC", (ts,)).fetchall()]

    def recent_posts(self, limit=20):
        return [dict(r) for r in self._q(
            "SELECT clips.*, jobs.campaign FROM clips JOIN jobs ON jobs.id=clips.job_id "
            "WHERE posted_at IS NOT NULL ORDER BY posted_at DESC LIMIT ?", (limit,)).fetchall()]

    # autopilot: what each source has already given us
    def seen(self, source, entry):
        return self._q("SELECT 1 FROM seen WHERE source=? AND entry=?", (source, entry)).fetchone() is not None

    def source_seen_any(self, source):
        return self._q("SELECT 1 FROM seen WHERE source=? LIMIT 1", (source,)).fetchone() is not None

    def mark_seen(self, source, entry):
        self._q("INSERT OR IGNORE INTO seen (source, entry, at) VALUES (?,?,?)", (source, entry, time.time()))

    def counts(self):
        out = {r["status"]: r["n"] for r in self._q("SELECT status, COUNT(*) n FROM clips GROUP BY status")}
        out["jobs_queued"] = self._q("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
        out["finds_new"] = self._q("SELECT COUNT(*) FROM finds WHERE status='new'").fetchone()[0]
        return out

    # trend scout finds
    def find_known(self, video_id):
        return self._q("SELECT 1 FROM finds WHERE video_id=?", (video_id,)).fetchone() is not None

    def save_find(self, f) -> int:
        """Insert a new find (returns 1) or refresh an old one's numbers and score (returns 0)."""
        now = time.time()
        cols = ("url", "title", "channel", "channel_id", "thumb", "published", "minutes", "views", "likes",
                "comments", "score", "reason", "campaign")
        if self.find_known(f["video_id"]):
            self._q(f"UPDATE finds SET {','.join(c + '=?' for c in cols)}, updated=? WHERE video_id=?",
                    (*(f.get(c) for c in cols), now, f["video_id"]))
            return 0
        self._q(f"INSERT INTO finds (video_id,{','.join(cols)},found,updated) VALUES (?{',?' * len(cols)},?,?)",
                (f["video_id"], *(f.get(c) for c in cols), now, now))
        return 1

    def finds(self, status="new", campaign_only=False, limit=60):
        sql = "SELECT * FROM finds WHERE status=?" + (" AND campaign!=''" if campaign_only else "")
        return [dict(r) for r in self._q(sql + " ORDER BY score DESC, found DESC LIMIT ?", (status, limit)).fetchall()]

    def get_find(self, video_id):
        r = self._q("SELECT * FROM finds WHERE video_id=?", (video_id,)).fetchone()
        return dict(r) if r else None

    def set_find(self, video_id, **fields):
        fields["updated"] = time.time()
        self._q(f"UPDATE finds SET {','.join(k + '=?' for k in fields)} WHERE video_id=?", (*fields.values(), video_id))

    def prune_finds(self, days=14):
        """Forget untouched finds after two weeks so the list stays fresh."""
        self._q("DELETE FROM finds WHERE status!='sent' AND updated < ?", (time.time() - days * 86400,))
