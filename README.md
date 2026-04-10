# JobAgent — Local Tech Job Aggregator

A self-hosted job aggregator that pulls from ~100 RSS feeds, serves a dark-mode dashboard, and uses a local Ollama AI model to match jobs to your resume.

---

## What It Does

JobAgent solves a simple problem: job hunting means checking dozens of sites every day. JobAgent pulls all of them into one place — locally, privately, with no paid subscriptions.

**Core capabilities:**

| Feature | Description |
|---------|-------------|
| RSS Feed Aggregation | Fetches up to 200 jobs/feed from ~99 tech job RSS feeds across WeWorkRemotely, RemoteOK, Jobicy, JobsCollider, HackerNews, and more |
| Live Search & Filters | Instant search across title, description, and source — with category, source, and date-range filters |
| AI Resume Matching | Upload your resume (PDF, DOCX, or TXT) — Ollama llama3.1 extracts your skill profile and scores every job 0–100 |
| Job Application Profile | Fill in the standard info companies ask beyond the resume — save once, export as PDF or Word doc |
| Dark-mode Dashboard | Responsive card grid with live progress panels, pagination, and sort controls |
| Fully local / private | No cloud services, no API keys required for core features. Your resume and job data never leave your machine |

---

## System Design

```mermaid
flowchart TD
    subgraph Sources["📡 Data Sources"]
        XLSX["Tech_Job_RSS_Feeds.xlsx\n(99 feeds)"]
        RSS1["WeWorkRemotely"]
        RSS2["RemoteOK"]
        RSS3["Jobicy / JobsCollider"]
        RSS4["HackerNews / Others"]
    end

    subgraph Fetcher["🔄 fetch_jobs.py"]
        LOAD["load_feeds()\nRead XLSX"]
        FETCH["fetch_feed()\nfeedparser + requests"]
        UPSERT["upsert_job()\nON CONFLICT(url)"]
    end

    subgraph DB["🗄️ jobs.db (SQLite)"]
        JOBS["jobs table\ntitle, url, source, category\ndescription, published_date\nmatch_score, match_reason"]
        RESUME["resume table\nfilename, text, uploaded_at"]
        PROFILE["app_profile table\nJSON blob of 12-section profile"]
    end

    subgraph Flask["🌐 app.py (Flask)"]
        INDEX["GET /\nRender dashboard"]
        RAPI["POST /api/refresh\nGET /api/refresh/stream (SSE)"]
        MAPI["POST /api/match\nGET /api/match/stream (SSE)"]
        RESAPI["POST /api/resume\nGET /api/resume\nDELETE /api/resume"]
        PROFAPI["GET/POST /api/profile\nGET /api/profile/export/pdf\nGET /api/profile/export/docx"]
    end

    subgraph Ollama["🤖 Ollama (local)"]
        LLM["llama3.1\nlocalhost:11434"]
        PARSE["extract_profile_from_resume()"]
        SCORE["ollama_score_batch()"]
        KWSCORE["keyword_score() pre-filter"]
    end

    subgraph UI["🖥️ Browser"]
        DASH["Job card grid\nSearch + filters\nSort + pagination"]
        PP["Progress panel (SSE)"]
        RMOD["Resume upload modal"]
        PMOD["Application Profile modal\nPDF / Word export"]
    end

    XLSX --> LOAD
    RSS1 & RSS2 & RSS3 & RSS4 --> FETCH
    LOAD --> FETCH
    FETCH --> UPSERT
    UPSERT --> JOBS

    JOBS --> INDEX
    INDEX --> DASH

    RAPI --> FETCH
    RAPI -.SSE.-> PP

    RESAPI --> RESUME
    RESUME --> PARSE
    PARSE --> LLM
    LLM --> KWSCORE
    KWSCORE --> SCORE
    SCORE --> LLM
    LLM --> JOBS

    MAPI -.SSE.-> PP

    PROFAPI --> PROFILE
    PROFAPI --> PMOD

    DASH --> UI
    PP --> UI
    RMOD --> UI
    PMOD --> UI
```

---

## Setup

```bash
pip install -r requirements.txt
```

**Optional — for AI matching:**
```bash
# Install Ollama: https://ollama.com
ollama pull llama3.1
ollama serve
```

---

## Usage

### Step 1 — Fetch jobs

```bash
python fetch_jobs.py
```

- Reads all 99 feeds from `Tech_Job_RSS_Feeds.xlsx`
- Stores jobs in `jobs.db` (SQLite) — ~900 jobs on first run
- UPSERTs on URL — safe to re-run to refresh
- Failed feeds logged to `fetch_errors.log`

### Step 2 — Start the dashboard

```bash
python app.py
```

Open **http://localhost:5000**

---

## Dashboard Guide

### Header Controls

| Control | What it does |
|---------|-------------|
| `25/feed` dropdown | Choose how many jobs to pull per feed on refresh: **25, 50, 100, or 200** |
| ⟳ Refresh Data | Fetches all RSS feeds at the selected limit — streams live progress |
| ↑ Upload Resume | Upload PDF, DOCX, or TXT — stored locally in `jobs.db` |
| ✦ Find AI Matches | Scores every job against your resume using Ollama llama3.1 |
| 📋 Application Profile | Fill in and export your full job application info |

### Sidebar Filters

- **Search** — live search across job title, description, source, and feed name
- **Category** — color-coded filter (Engineering, AI/ML, DevOps, Data, Security, Design, etc.)
- **Source** — filter by specific job board
- **Date Range** — Today / Last 7 Days / Last 30 Days / All Time
- **Sort** — Newest, Oldest, Source A–Z, Best AI Match
- **Min Match Score** — slider to show only jobs above a match threshold (appears after AI matching)

### Job Cards

Each card shows the job title (linked), source badge, category badge, optional AI match score with reasoning, time since posted, and a snippet of the description. Cards with ≥75% match score are highlighted in green.

---

## AI Resume Matching

1. Click **↑ Upload Resume** and upload your PDF, DOCX, or TXT resume
2. Click **✦ Find AI Matches**
3. Watch the progress panel — Ollama first does a fast keyword pre-score across all jobs, then deep-scores the top 120 matches in batches of 8
4. Cards update live with scores and one-line reasons
5. Use **Sort → Best AI Match** and the **Min Match Score** slider to surface the best fits

Requires Ollama running locally with `llama3.1`. Start it with:
```bash
ollama serve
```

---

## Job Application Profile

The **📋 Application Profile** stores the standard information every job application asks for — beyond your resume:

| Section | Fields |
|---------|--------|
| 1. Personal Info | Name, email, phone, location, LinkedIn, GitHub, portfolio |
| 2. Work Eligibility | Authorization, visa sponsorship, remote/relocate willingness, start date |
| 3. Work History | 2 positions with title, company, dates, manager, responsibilities |
| 4. Education | 2 degrees with school, major, graduation date, GPA |
| 5. Skills | Technical skills, soft skills, licenses/certifications |
| 6. Screening Questions | Why this company, relevant project, role-specific answer |
| 7. Portfolio | 2 work sample links + notes |
| 8. References | 3 references with name, title, email, phone |
| 9. EEO Info | Gender, ethnicity, veteran/disability status (optional) |
| 10. Compliance | Background check consent, criminal history, drug screening |
| 11. Compensation | Desired salary range, current salary, notes |
| 12. Assessments | Notes on aptitude tests / coding challenges |

**Save** stores your profile in `jobs.db`. **Download PDF** or **Download Word** exports a formatted document you can reference while filling out applications.

---

## Files

| File | Purpose |
|------|---------|
| `fetch_jobs.py` | RSS fetcher — reads XLSX, fetches all feeds, stores to SQLite |
| `app.py` | Flask server — dashboard UI, all API endpoints, AI matching |
| `requirements.txt` | Python dependencies |
| `Tech_Job_RSS_Feeds.xlsx` | 99 RSS feed URLs across 10 categories |
| `jobs.db` | SQLite database — jobs, resume, and application profile |
| `fetch_errors.log` | Failed feed log (created on first fetch) |

---

## Re-fetching / Scheduling

Re-run `python fetch_jobs.py` at any time, or use the **⟳ Refresh Data** button in the dashboard (select your per-feed limit first).

To schedule automatic refreshes every 6 hours on macOS:

```bash
# crontab -e
0 */6 * * * cd /path/to/JobAggregatorV1 && /path/to/python fetch_jobs.py >> fetch_cron.log 2>&1
```
