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

## Firecrawl Scraping

In addition to RSS feeds, JobAgent can scrape 36 job boards directly using [Firecrawl](https://www.firecrawl.dev).

### Get an API key
Sign up at **https://www.firecrawl.dev** — free tier available.

### CLI usage
```bash
# Basic — scrape all 36 boards for "AI Engineer" remote jobs
python firecrawl_scraper.py --api-key fc-YOUR_KEY --job-title "AI Engineer" --location "remote" --limit 25

# Multiple titles, specific sites
python firecrawl_scraper.py --job-title "AI Engineer, ML Engineer, Backend Engineer" \
    --location "Atlanta, GA" --limit 10 --sites "greenhouse.io,lever.co,openai.com"

# Disable Ollama pre-filtering
python firecrawl_scraper.py --job-title "Software Engineer" --location "remote" --use-ollama false
```

**Flags:**
| Flag | Default | Description |
|------|---------|-------------|
| `--api-key` | saved | Firecrawl API key (saved to `.firecrawl_config.json` after first use) |
| `--job-title` | `Software Engineer` | Comma-separated job titles to search |
| `--location` | `remote` | `remote`, `any`, or a city/state like `Atlanta, GA` |
| `--limit` | `25` | Max jobs per site (1–100) |
| `--sites` | all | Comma-separated site slugs to target |
| `--use-ollama` | `true` | Pre-rank sites with local Ollama llama3.1 |

### Ollama pre-filtering
If Ollama is running locally with `llama3.1`, the scraper asks it to rank the 36 job boards by relevance to your job title and location before making any Firecrawl API calls — saving credits and surfacing better results first.

Start Ollama (if not already running):
```bash
ollama run llama3.1
```

### Dashboard integration
Click **🔥 Scrape Job Boards** in the top nav to open the Firecrawl panel — configure your search and watch live progress without leaving the browser. Results appear in the job feed automatically after the scrape completes.

### Files created
| File | Purpose |
|------|---------|
| `firecrawl_scraper.py` | Scraper CLI — Firecrawl + Ollama pipeline |
| `.firecrawl_config.json` | Saved API key and last-used settings |
| `firecrawl_errors.log` | Per-site error log |

---

## Re-fetching / Scheduling

Re-run `python fetch_jobs.py` at any time to refresh. To schedule it every 6 hours on macOS:

```bash
# Add to crontab (crontab -e)
0 */6 * * * cd /path/to/JobAgentV1 && /path/to/python fetch_jobs.py >> fetch_cron.log 2>&1
```
