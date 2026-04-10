#!/usr/bin/env python3
"""
fetch_jobs.py — Fetches job listings from RSS feeds defined in Tech_Job_RSS_Feeds.xlsx
and stores them in a local SQLite database (jobs.db).
"""

import re
import sqlite3
import time
import logging
import os
from datetime import datetime, timezone

import feedparser
import openpyxl
import requests

# ── Config ─────────────────────────────────────────────────────────────────────
BASE_DIR        = os.path.dirname(os.path.abspath(__file__))
XLSX_PATH       = os.path.join(BASE_DIR, "Tech_Job_RSS_Feeds.xlsx")
DB_PATH         = os.path.join(BASE_DIR, "jobs.db")
ERROR_LOG       = os.path.join(BASE_DIR, "fetch_errors.log")
DELAY           = 0.5   # seconds between requests
MAX_JOBS        = 25    # max entries to pull per feed
DESC_LIMIT      = 500   # chars to store for description
REQUEST_TIMEOUT = 15    # seconds

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    filename=ERROR_LOG,
    level=logging.ERROR,
    format="%(asctime)s  %(levelname)s  %(message)s",
)


# ── Database ───────────────────────────────────────────────────────────────────
def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            title          TEXT,
            url            TEXT UNIQUE,
            published_date TEXT,
            source         TEXT,
            feed_name      TEXT,
            category       TEXT,
            description    TEXT,
            fetched_at     TEXT,
            match_score    INTEGER DEFAULT NULL,
            match_reason   TEXT    DEFAULT NULL
        )
    """)
    # Add match columns to existing DBs that predate this schema
    for col, typedef in (("match_score", "INTEGER DEFAULT NULL"),
                         ("match_reason", "TEXT DEFAULT NULL")):
        try:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typedef}")
        except Exception:
            pass  # column already exists

    conn.execute("CREATE INDEX IF NOT EXISTS idx_url      ON jobs(url)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_category ON jobs(category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_published ON jobs(published_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_score    ON jobs(match_score)")
    conn.commit()


def upsert_job(conn: sqlite3.Connection, job: dict) -> None:
    conn.execute("""
        INSERT INTO jobs (title, url, published_date, source, feed_name, category, description, fetched_at)
        VALUES (:title, :url, :published_date, :source, :feed_name, :category, :description, :fetched_at)
        ON CONFLICT(url) DO UPDATE SET
            title          = excluded.title,
            published_date = excluded.published_date,
            source         = excluded.source,
            feed_name      = excluded.feed_name,
            category       = excluded.category,
            description    = excluded.description,
            fetched_at     = excluded.fetched_at
    """, job)


# ── XLSX Reader ────────────────────────────────────────────────────────────────
def load_feeds(xlsx_path: str) -> list[dict]:
    """
    Read the workbook and return a list of feed dicts (deduplicated by URL).
    Layout: #, Source, Feed Name, RSS URL, Category, Status
    """
    wb    = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    seen  = set()
    feeds = []

    for sheet in wb.worksheets:
        rows = list(sheet.iter_rows(values_only=True))
        if not rows:
            continue

        header_row_idx = -1
        col_map        = {}
        current_cat    = "General"

        for i, row in enumerate(rows[:10]):
            row_norm = [str(c).lower().strip() if c else "" for c in row]
            if any("url" in cell for cell in row_norm if cell):
                header_row_idx = i
                for j, cell in enumerate(row_norm):
                    if "url" in cell:
                        col_map["url"] = j
                    elif cell in ("source", "company", "site"):
                        col_map["source"] = j
                    elif "feed" in cell and "name" in cell:
                        col_map["feed_name"] = j
                    elif cell in ("name", "feed") and "feed_name" not in col_map:
                        col_map["feed_name"] = j
                    elif cell in ("category", "type", "tag"):
                        col_map["category"] = j
                break

        if "url" not in col_map:
            continue

        for row in rows[header_row_idx + 1:]:
            if not any(row):
                continue

            first_cell = str(row[0] or "").strip()
            if first_cell and not str(row[col_map["url"]] or "").startswith("http"):
                m = re.match(r"[\s\W]*([\w/\s]+?)[\s\W]*(?:\(|$)", first_cell)
                if m:
                    current_cat = m.group(1).strip()
                continue

            url = str(row[col_map["url"]] or "").strip()
            if not url.startswith("http") or url in seen:
                continue
            seen.add(url)

            source    = str(row[col_map.get("source", 0)] or "").strip() or "Unknown"
            feed_name = str(row[col_map.get("feed_name", 1)] or "").strip() or source
            category  = str(row[col_map.get("category", current_cat)] or "").strip() or current_cat
            feeds.append({"url": url, "source": source, "feed_name": feed_name, "category": category})

    wb.close()
    return feeds


# ── Feed Fetcher ───────────────────────────────────────────────────────────────
def parse_date(entry) -> str:
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        t = getattr(entry, attr, None)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc).isoformat()
            except Exception:
                pass
    return datetime.now(timezone.utc).isoformat()


def fetch_feed(feed_meta: dict, max_jobs: int = MAX_JOBS) -> list[dict]:
    url       = feed_meta["url"]
    source    = feed_meta["source"]
    feed_name = feed_meta["feed_name"]
    category  = feed_meta["category"]
    now_str   = datetime.now(timezone.utc).isoformat()

    headers  = {"User-Agent": "Mozilla/5.0 (JobAggregator/1.0; +https://github.com)"}
    response = requests.get(url, timeout=REQUEST_TIMEOUT, headers=headers)
    response.raise_for_status()

    parsed = feedparser.parse(response.content)
    jobs   = []

    for entry in parsed.entries[:max_jobs]:
        title = (getattr(entry, "title", "") or "").strip() or "Untitled"
        link  = (getattr(entry, "link",  "") or "").strip()
        if not link:
            continue

        summary = ""
        for attr in ("summary", "description", "content"):
            val = getattr(entry, attr, None)
            if val:
                if isinstance(val, list):
                    val = val[0].get("value", "") if val else ""
                val = re.sub(r"<[^>]+>", " ", str(val))
                val = re.sub(r"\s+", " ", val).strip()
                summary = val[:DESC_LIMIT]
                break

        jobs.append({
            "title":          title,
            "url":            link,
            "published_date": parse_date(entry),
            "source":         source,
            "feed_name":      feed_name,
            "category":       category,
            "description":    summary,
            "fetched_at":     now_str,
        })

    return jobs


# ── Exported run_fetch ─────────────────────────────────────────────────────────
def run_fetch(db_path: str = DB_PATH, progress_callback=None, max_jobs: int = MAX_JOBS) -> dict:
    """
    Fetch all feeds and store to db_path.
    progress_callback(event_type, data) is called for each step:
      'start'  → {'total': N}
      'feed'   → {'index': i, 'total': N, 'feed': name, 'source': src,
                  'count': jobs, 'status': 'ok'|'error', 'error': str}
      'done'   → {'attempted': N, 'succeeded': N, 'failed': N, 'jobs': N}
    Returns the same dict as the 'done' payload.
    """
    feeds = load_feeds(XLSX_PATH)
    if progress_callback:
        progress_callback("start", {"total": len(feeds), "max_jobs": max_jobs})

    conn = sqlite3.connect(db_path)
    init_db(conn)

    stats = {"attempted": 0, "succeeded": 0, "failed": 0, "jobs": 0}

    for i, feed in enumerate(feeds, 1):
        stats["attempted"] += 1
        try:
            jobs = fetch_feed(feed, max_jobs=max_jobs)
            for job in jobs:
                upsert_job(conn, job)
            conn.commit()
            stats["succeeded"] += 1
            stats["jobs"]      += len(jobs)
            if progress_callback:
                progress_callback("feed", {
                    "index": i, "total": len(feeds),
                    "feed": feed["feed_name"], "source": feed["source"],
                    "count": len(jobs), "status": "ok",
                })
        except Exception as exc:
            stats["failed"] += 1
            logging.error("Feed: %s | URL: %s | Error: %s", feed["feed_name"], feed["url"], exc)
            if progress_callback:
                progress_callback("feed", {
                    "index": i, "total": len(feeds),
                    "feed": feed["feed_name"], "source": feed["source"],
                    "count": 0, "status": "error", "error": str(exc),
                })
        time.sleep(DELAY)

    conn.close()
    if progress_callback:
        progress_callback("done", stats)
    return stats


# ── CLI entry point ────────────────────────────────────────────────────────────
def _cli_callback(event, data):
    if event == "start":
        print(f"\nFound {data['total']} feeds.\n")
    elif event == "feed":
        idx, tot = data["index"], data["total"]
        if data["status"] == "ok":
            print(f"[{idx:>3}/{tot}] {data['feed']} ({data['source']}) → {data['count']} jobs")
        else:
            print(f"[{idx:>3}/{tot}] {data['feed']} ({data['source']}) → FAILED: {data.get('error','')}")
    elif event == "done":
        d = data
        print(f"\n{'='*60}\n  SUMMARY\n{'='*60}")
        print(f"  Feeds attempted : {d['attempted']}")
        print(f"  Feeds succeeded : {d['succeeded']}")
        print(f"  Feeds failed    : {d['failed']}")
        print(f"  Total jobs stored: {d['jobs']}")
        print(f"{'='*60}\nDone. Run `python app.py` to view the dashboard.\n")


def main():
    print("=" * 60)
    print("  Job Aggregator — RSS Fetcher")
    print("=" * 60)
    run_fetch(progress_callback=_cli_callback)


if __name__ == "__main__":
    main()
