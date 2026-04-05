# JobAgent — Local Tech Job Aggregator

A local RSS-based job aggregator that pulls from ~100 tech job feeds and serves a dark-mode dashboard at `http://localhost:5000`.

## Setup

```bash
pip install -r requirements.txt
```

## Usage

### 1. Fetch jobs (first run ~5–10 min)
```bash
python fetch_jobs.py
```
- Hits all 99 RSS feeds from `Tech_Job_RSS_Feeds.xlsx`
- Stores jobs in `jobs.db` (SQLite, ~900+ jobs on first run)
- UPSERTs on URL — safe to re-run anytime to refresh
- Failed feeds logged to `fetch_errors.log` (404s / 403s are expected for some sources)

### 2. Start the dashboard
```bash
python app.py
```
Then open **http://localhost:5000**

## Dashboard Features

- **Live search** — filters title, description, and source as you type
- **Category filter** — color-coded badges (Engineering, AI/ML, DevOps, Data Science, Security, etc.)
- **Source filter** — filter by site (WeWorkRemotely, RemoteOK, Jobicy, JobsCollider, HackerNews, etc.)
- **Date range** — Today / Last 7 Days / Last 30 Days / All Time
- **Sort** — Newest first, Oldest first, Source A–Z
- **Result count** — "Showing X of Y jobs"
- **Load more** — paginated in batches of 200
- **Clear all filters** button

## Files

| File | Purpose |
|------|---------|
| `fetch_jobs.py` | RSS fetcher — reads XLSX, fetches feeds, stores to SQLite |
| `app.py` | Flask web server + embedded dark-mode UI |
| `requirements.txt` | Python dependencies |
| `Tech_Job_RSS_Feeds.xlsx` | 99 RSS feed URLs across 10 categories |
| `jobs.db` | SQLite database (created after first fetch) |
| `fetch_errors.log` | Failed feed log (created after first fetch) |

## Re-fetching / Scheduling

Re-run `python fetch_jobs.py` at any time to refresh. To schedule it every 6 hours on macOS:

```bash
# Add to crontab (crontab -e)
0 */6 * * * cd /path/to/JobAgentV1 && /path/to/python fetch_jobs.py >> fetch_cron.log 2>&1
```
