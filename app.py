#!/usr/bin/env python3
"""
app.py — JobAgent dashboard with live refresh, resume upload, and Ollama AI matching.
"""

import io
import json
import os
import queue
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

# PDF / DOCX export
try:
    from fpdf import FPDF
    _FPDF_OK = True
except ImportError:
    _FPDF_OK = False

try:
    import docx as _docx_mod
    _DOCX_OK = True
except ImportError:
    _DOCX_OK = False

import requests
from flask import Flask, Response, jsonify, render_template_string, request

from fetch_jobs import init_db, run_fetch

# ── Config ─────────────────────────────────────────────────────────────────────
BASE_DIR      = os.path.dirname(os.path.abspath(__file__))
DB_PATH       = os.path.join(BASE_DIR, "jobs.db")
OLLAMA_URL    = "http://localhost:11434/api/generate"
OLLAMA_MODEL  = "llama3.1"
MATCH_BATCH   = 8   # jobs per Ollama batch
MATCH_TOP_N   = 120 # keyword-pre-filter before Ollama scoring

app = Flask(__name__)

# ── Background task state ──────────────────────────────────────────────────────
_refresh_state = {"running": False, "progress": [], "stats": None, "error": None}
_match_state   = {"running": False, "progress": [], "done": False, "error": None}
_state_lock    = threading.Lock()


# ── DB helpers ─────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema():
    if not os.path.exists(DB_PATH):
        return
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    # resume table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS resume (
            id          INTEGER PRIMARY KEY,
            filename    TEXT,
            text        TEXT,
            uploaded_at TEXT
        )
    """)
    conn.commit()
    conn.close()


# ── Resume text extraction ─────────────────────────────────────────────────────
def extract_text_from_upload(file_storage) -> str:
    filename = (file_storage.filename or "").lower()
    data     = file_storage.read()

    if filename.endswith(".pdf"):
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(data))
        return "\n".join(
            page.extract_text() or "" for page in reader.pages
        ).strip()

    if filename.endswith(".docx"):
        import docx
        doc = docx.Document(io.BytesIO(data))
        return "\n".join(p.text for p in doc.paragraphs).strip()

    # Plain text / markdown
    return data.decode("utf-8", errors="ignore").strip()


# ── Time helpers ───────────────────────────────────────────────────────────────
def time_ago(iso_str: str) -> str:
    if not iso_str:
        return "Unknown"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        diff    = datetime.now(timezone.utc) - dt
        seconds = int(diff.total_seconds())
        if seconds < 60:   return "just now"
        if seconds < 3600: m = seconds // 60;   return f"{m}m ago"
        if seconds < 86400:h = seconds // 3600;  return f"{h}h ago"
        d = seconds // 86400
        if d < 30:  return f"{d}d ago"
        if d < 365: mo = d // 30;  return f"{mo}mo ago"
        return f"{d // 365}y ago"
    except Exception:
        return iso_str[:10] if iso_str else "Unknown"


CATEGORY_COLORS = {
    "engineering":  "#3b82f6",
    "ai/ml":        "#8b5cf6",
    "ai":           "#8b5cf6",
    "ml":           "#8b5cf6",
    "data science": "#06b6d4",
    "data":         "#06b6d4",
    "devops":       "#f59e0b",
    "security":     "#ef4444",
    "product":      "#10b981",
    "design":       "#ec4899",
    "marketing":    "#f97316",
    "web3":         "#a855f7",
    "blockchain":   "#a855f7",
    "general":      "#6b7280",
}

def category_color(cat: str) -> str:
    return CATEGORY_COLORS.get((cat or "general").lower(), "#6b7280")


# ── Ollama helpers ─────────────────────────────────────────────────────────────
def ollama_available() -> bool:
    try:
        r = requests.get("http://localhost:11434/api/tags", timeout=3)
        return r.status_code == 200
    except Exception:
        return False


def ollama_generate(prompt: str, timeout: int = 120) -> str:
    r = requests.post(
        OLLAMA_URL,
        json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json().get("response", "")


def extract_profile_from_resume(resume_text: str) -> dict:
    prompt = f"""You are a resume parser. Extract a structured profile from this resume.
Respond ONLY with valid JSON — no explanation, no markdown fences.

Format:
{{
  "job_titles": ["list of job titles the candidate is targeting or has held"],
  "skills": ["skill1", "skill2", ...],
  "experience_years": 4,
  "summary": "2-sentence candidate summary"
}}

RESUME:
{resume_text[:4000]}
"""
    raw = ollama_generate(prompt, timeout=90)
    # Extract the JSON block even if model adds extra text
    m = re.search(r"\{[\s\S]+\}", raw)
    if not m:
        return {"job_titles": [], "skills": [], "experience_years": 0, "summary": ""}
    try:
        return json.loads(m.group(0))
    except Exception:
        return {"job_titles": [], "skills": [], "experience_years": 0, "summary": ""}


def keyword_score(job: dict, profile: dict) -> int:
    """Fast keyword-based pre-score (0-100) before Ollama deep scoring."""
    text   = f"{job['title']} {job['description']}".lower()
    skills = [s.lower() for s in profile.get("skills", [])]
    titles = [t.lower() for t in profile.get("job_titles", [])]

    skill_score = 0
    if skills:
        matched     = sum(1 for s in skills if s in text)
        skill_score = int((matched / len(skills)) * 65)

    title_score = 0
    for t in titles:
        words = t.split()
        if any(w in text for w in words if len(w) > 3):
            title_score = 35
            break

    return min(skill_score + title_score, 100)


def ollama_score_batch(resume_text: str, jobs: list[dict]) -> list[dict]:
    """Send a batch of jobs to Ollama for match scoring. Returns list of {url, score, reason}."""
    jobs_payload = [
        {"id": j["url"], "title": j["title"],
         "description": (j["description"] or "")[:250]}
        for j in jobs
    ]
    prompt = f"""You are a job-match assistant. Score how well each job fits the candidate.

CANDIDATE RESUME (excerpt):
{resume_text[:2500]}

JOBS (JSON):
{json.dumps(jobs_payload, indent=2)}

Respond ONLY with a JSON array — no markdown, no explanation:
[{{"id": "<url>", "score": 85, "reason": "one-line reason"}}]

Score 0-100 where 100 = perfect match.
"""
    raw = ollama_generate(prompt, timeout=180)
    m   = re.search(r"\[[\s\S]+\]", raw)
    if not m:
        return []
    try:
        return json.loads(m.group(0))
    except Exception:
        return []


# ── Background: Refresh ────────────────────────────────────────────────────────
def _do_refresh(max_jobs: int = 25):
    q = queue.Queue()

    def cb(event, data):
        q.put((event, data))

    def worker():
        try:
            run_fetch(db_path=DB_PATH, progress_callback=cb, max_jobs=max_jobs)
        except Exception as exc:
            q.put(("error", str(exc)))
        finally:
            q.put(("__done__", None))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return q


# ── Background: Matching ───────────────────────────────────────────────────────
def _do_match(resume_text: str, notify: queue.Queue):
    try:
        notify.put({"type": "status", "msg": "Extracting skills profile from resume…"})

        profile = extract_profile_from_resume(resume_text)
        skills  = profile.get("skills", [])
        notify.put({
            "type": "profile",
            "msg":  f"Profile extracted — {len(skills)} skills found: {', '.join(skills[:8])}{'…' if len(skills) > 8 else ''}",
            "profile": profile,
        })

        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT url, title, description FROM jobs ORDER BY published_date DESC"
        ).fetchall()
        jobs_all = [dict(r) for r in rows]
        conn.close()

        notify.put({"type": "status", "msg": f"Keyword pre-scoring {len(jobs_all)} jobs…"})

        # Fast keyword pre-score
        for j in jobs_all:
            j["_kscore"] = keyword_score(j, profile)
        jobs_all.sort(key=lambda x: x["_kscore"], reverse=True)

        # Save keyword scores immediately so UI can show something
        conn = sqlite3.connect(DB_PATH)
        for j in jobs_all:
            conn.execute(
                "UPDATE jobs SET match_score=?, match_reason=? WHERE url=?",
                (j["_kscore"], "Keyword match", j["url"])
            )
        conn.commit()
        conn.close()
        notify.put({"type": "keyword_done", "msg": "Keyword scores applied. Starting deep AI analysis on top matches…"})

        # Deep Ollama scoring on top N
        top_jobs = jobs_all[:MATCH_TOP_N]
        batches  = [top_jobs[i:i + MATCH_BATCH] for i in range(0, len(top_jobs), MATCH_BATCH)]
        total_b  = len(batches)

        for bi, batch in enumerate(batches, 1):
            notify.put({
                "type": "batch",
                "msg":  f"AI scoring batch {bi}/{total_b} ({len(batch)} jobs)…",
                "batch": bi, "total": total_b,
            })
            results = ollama_score_batch(resume_text, batch)
            if results:
                conn = sqlite3.connect(DB_PATH)
                for r in results:
                    conn.execute(
                        "UPDATE jobs SET match_score=?, match_reason=? WHERE url=?",
                        (r.get("score"), r.get("reason", ""), r.get("id"))
                    )
                conn.commit()
                conn.close()

        notify.put({"type": "done", "msg": f"AI matching complete! Scored {len(top_jobs)} jobs."})

    except Exception as exc:
        notify.put({"type": "error", "msg": str(exc)})


# ═══════════════════════════════════════════════════════════════════════════════
# Flask routes
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    if not os.path.exists(DB_PATH):
        return ("<h2 style='font-family:sans-serif;padding:40px;color:#e2e8f0;"
                "background:#0f1117;min-height:100vh'>No jobs.db found. "
                "Run <code>python fetch_jobs.py</code> first.</h2>"), 503

    ensure_schema()
    conn = get_db()

    rows = conn.execute(
        "SELECT title, url, published_date, source, feed_name, category, "
        "description, match_score, match_reason FROM jobs ORDER BY published_date DESC"
    ).fetchall()
    jobs = [dict(r) for r in rows]

    last_row    = conn.execute("SELECT MAX(fetched_at) as t FROM jobs").fetchone()
    last_updated= time_ago(last_row["t"]) if last_row and last_row["t"] else "Never"

    cat_rows  = conn.execute("SELECT DISTINCT category FROM jobs WHERE category IS NOT NULL ORDER BY category").fetchall()
    src_rows  = conn.execute("SELECT DISTINCT source   FROM jobs WHERE source   IS NOT NULL ORDER BY source").fetchall()
    categories= [(r["category"], category_color(r["category"])) for r in cat_rows]
    sources   = [r["source"] for r in src_rows]

    # Resume info
    res_row   = conn.execute("SELECT filename, uploaded_at FROM resume ORDER BY id DESC LIMIT 1").fetchone()
    resume_info = dict(res_row) if res_row else None

    conn.close()

    cat_colors_dict = {cat.lower(): color for cat, color in categories}
    has_scores      = any(j["match_score"] is not None for j in jobs)

    return render_template_string(
        HTML_TEMPLATE,
        jobs_json       = json.dumps(jobs, default=str),
        cat_colors_json = json.dumps(cat_colors_dict),
        total_jobs      = len(jobs),
        last_updated    = last_updated,
        categories      = categories,
        sources         = sources,
        resume_info     = resume_info,
        has_scores      = has_scores,
    )


# ── Refresh endpoints ──────────────────────────────────────────────────────────
@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    with _state_lock:
        if _refresh_state["running"]:
            return jsonify({"error": "Refresh already running"}), 409
        _refresh_state.update({"running": True, "progress": [], "stats": None, "error": None})
    body     = request.get_json(force=True, silent=True) or {}
    max_jobs = int(body.get("max_jobs", 25))
    max_jobs = max_jobs if max_jobs in (25, 50, 100, 200) else 25
    _refresh_state["max_jobs"] = max_jobs
    return jsonify({"status": "started", "max_jobs": max_jobs})


@app.route("/api/refresh/stream")
def api_refresh_stream():
    def generate():
        with _state_lock:
            max_jobs = _refresh_state.get("max_jobs", 25)
        q    = _do_refresh(max_jobs=max_jobs)
        done = False
        while not done:
            try:
                event, data = q.get(timeout=60)
            except queue.Empty:
                yield "data: {\"type\":\"heartbeat\"}\n\n"
                continue

            if event == "__done__":
                done = True
                with _state_lock:
                    _refresh_state["running"] = False
                yield f"data: {{\"type\":\"close\"}}\n\n"
                break
            elif event == "error":
                with _state_lock:
                    _refresh_state["running"] = False
                    _refresh_state["error"]   = data
                yield f"data: {json.dumps({'type':'error','msg':data})}\n\n"
                break
            else:
                payload = json.dumps({"type": event, "data": data})
                with _state_lock:
                    _refresh_state["progress"].append(payload)
                    if event == "done":
                        _refresh_state["stats"] = data
                yield f"data: {payload}\n\n"

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── Resume endpoints ───────────────────────────────────────────────────────────
@app.route("/api/resume", methods=["GET"])
def api_resume_get():
    if not os.path.exists(DB_PATH):
        return jsonify({"resume": None})
    ensure_schema()
    conn = get_db()
    row  = conn.execute("SELECT filename, uploaded_at, substr(text,1,300) as preview FROM resume ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return jsonify({"resume": dict(row) if row else None})


@app.route("/api/resume", methods=["POST"])
def api_resume_post():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "Empty filename"}), 400

    allowed = (".pdf", ".docx", ".txt", ".md")
    if not any(f.filename.lower().endswith(ext) for ext in allowed):
        return jsonify({"error": f"Unsupported file type. Use: {', '.join(allowed)}"}), 400

    try:
        text = extract_text_from_upload(f)
    except Exception as exc:
        return jsonify({"error": f"Could not read file: {exc}"}), 500

    if len(text) < 50:
        return jsonify({"error": "Extracted text is too short — check the file"}), 400

    ensure_schema()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM resume")
    conn.execute(
        "INSERT INTO resume (filename, text, uploaded_at) VALUES (?,?,?)",
        (f.filename, text, datetime.now(timezone.utc).isoformat())
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "filename": f.filename, "chars": len(text)})


@app.route("/api/resume", methods=["DELETE"])
def api_resume_delete():
    if not os.path.exists(DB_PATH):
        return jsonify({"status": "ok"})
    ensure_schema()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM resume")
    conn.execute("UPDATE jobs SET match_score=NULL, match_reason=NULL")
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


# ── Match endpoints ────────────────────────────────────────────────────────────
@app.route("/api/match", methods=["POST"])
def api_match():
    with _state_lock:
        if _match_state["running"]:
            return jsonify({"error": "Matching already running"}), 409

    ensure_schema()
    conn = get_db()
    row  = conn.execute("SELECT text FROM resume ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "Upload a resume first"}), 400

    if not ollama_available():
        return jsonify({"error": "Ollama is not running. Start it with: ollama serve"}), 503

    resume_text = row["text"]
    notify_q    = queue.Queue()

    with _state_lock:
        _match_state.update({"running": True, "progress": [], "done": False, "error": None})

    def worker():
        _do_match(resume_text, notify_q)
        with _state_lock:
            _match_state["running"] = False
            _match_state["done"]    = True

    threading.Thread(target=worker, daemon=True).start()

    # Store queue reference so SSE can read it
    app.config["_match_q"] = notify_q
    return jsonify({"status": "started"})


@app.route("/api/match/stream")
def api_match_stream():
    def generate():
        q = app.config.get("_match_q")
        if not q:
            yield "data: {\"type\":\"error\",\"msg\":\"No match job running\"}\n\n"
            return
        while True:
            try:
                msg = q.get(timeout=120)
            except queue.Empty:
                yield "data: {\"type\":\"heartbeat\"}\n\n"
                continue
            yield f"data: {json.dumps(msg)}\n\n"
            if msg.get("type") in ("done", "error"):
                break

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/match/scores")
def api_match_scores():
    """Return all scores so the frontend can update cards without full reload."""
    if not os.path.exists(DB_PATH):
        return jsonify([])
    conn = get_db()
    rows = conn.execute(
        "SELECT url, match_score, match_reason FROM jobs WHERE match_score IS NOT NULL"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/match/clear", methods=["POST"])
def api_match_clear():
    if not os.path.exists(DB_PATH):
        return jsonify({"status": "ok"})
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE jobs SET match_score=NULL, match_reason=NULL")
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


# ── Job Application Profile ───────────────────────────────────────────────────
def _ensure_profile_table():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_profile (
            id         INTEGER PRIMARY KEY,
            data       TEXT,
            updated_at TEXT
        )
    """)
    conn.commit()
    conn.close()


@app.route("/api/profile", methods=["GET"])
def api_profile_get():
    if not os.path.exists(DB_PATH):
        return jsonify({"profile": None})
    _ensure_profile_table()
    conn = sqlite3.connect(DB_PATH)
    row  = conn.execute("SELECT data, updated_at FROM app_profile ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    if not row:
        return jsonify({"profile": None})
    try:
        return jsonify({"profile": json.loads(row[0]), "updated_at": row[1]})
    except Exception:
        return jsonify({"profile": None})


@app.route("/api/profile", methods=["POST"])
def api_profile_save():
    data = request.get_json(force=True, silent=True) or {}
    if not data:
        return jsonify({"error": "No data provided"}), 400
    ensure_schema()
    _ensure_profile_table()
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM app_profile")
    conn.execute("INSERT INTO app_profile (data, updated_at) VALUES (?,?)",
                 (json.dumps(data), now))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "updated_at": now})


def _build_profile_pdf(profile: dict) -> bytes:
    """Render the job application profile as a PDF and return bytes."""
    from fpdf import FPDF

    class PDF(FPDF):
        def header(self):
            self.set_font("Helvetica", "B", 16)
            self.set_text_color(99, 102, 241)
            self.cell(0, 10, "Job Application Profile", ln=True, align="C")
            self.set_text_color(148, 163, 184)
            self.set_font("Helvetica", "", 9)
            self.cell(0, 6, f"Generated {datetime.now().strftime('%B %d, %Y')}", ln=True, align="C")
            self.set_draw_color(42, 45, 58)
            self.line(10, self.get_y() + 2, 200, self.get_y() + 2)
            self.ln(6)

        def section(self, title):
            self.set_font("Helvetica", "B", 11)
            self.set_text_color(99, 102, 241)
            self.cell(0, 8, title, ln=True)
            self.set_text_color(226, 232, 240)

        def field(self, label, value):
            if not value:
                return
            self.set_font("Helvetica", "B", 9)
            self.set_text_color(148, 163, 184)
            self.cell(55, 6, label + ":", ln=False)
            self.set_font("Helvetica", "", 9)
            self.set_text_color(226, 232, 240)
            self.multi_cell(0, 6, str(value))

    pdf = PDF()
    pdf.set_margins(14, 14, 14)
    pdf.set_auto_page_break(auto=True, margin=14)
    pdf.set_fill_color(15, 17, 23)
    pdf.add_page()
    pdf.set_text_color(226, 232, 240)

    sections = _profile_sections()
    for sec in sections:
        pdf.section(sec["title"])
        for group in sec.get("groups", []):
            for field in group.get("fields", []):
                key = field["key"]
                val = profile.get(key, "")
                if val:
                    pdf.field(field["label"], val)
        pdf.ln(3)

    return pdf.output(dest="S").encode("latin-1")


def _build_profile_docx(profile: dict) -> bytes:
    """Render the job application profile as a .docx and return bytes."""
    import docx
    from docx.shared import Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    doc = docx.Document()

    # Title
    title = doc.add_heading("Job Application Profile", 0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER

    sub = doc.add_paragraph(f"Generated {datetime.now().strftime('%B %d, %Y')}")
    sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    sub.runs[0].font.color.rgb = RGBColor(0x94, 0xa3, 0xb8)

    sections = _profile_sections()
    for sec in sections:
        doc.add_heading(sec["title"], level=1)
        for group in sec.get("groups", []):
            for field in group.get("fields", []):
                key = field["key"]
                val = profile.get(key, "")
                if val:
                    p = doc.add_paragraph()
                    run_lbl = p.add_run(field["label"] + ": ")
                    run_lbl.bold = True
                    p.add_run(str(val))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _profile_sections() -> list:
    """Canonical list of all profile sections and their fields."""
    return [
        {
            "title": "1. Basic Personal Info",
            "groups": [{"fields": [
                {"key": "full_name",   "label": "Full Name",       "type": "text"},
                {"key": "email",       "label": "Email",           "type": "email"},
                {"key": "phone",       "label": "Phone",           "type": "tel"},
                {"key": "city",        "label": "City",            "type": "text"},
                {"key": "state",       "label": "State / Province","type": "text"},
                {"key": "country",     "label": "Country",         "type": "text"},
                {"key": "linkedin",    "label": "LinkedIn URL",    "type": "url"},
                {"key": "portfolio",   "label": "Portfolio / Website","type": "url"},
                {"key": "github",      "label": "GitHub URL",      "type": "url"},
            ]}],
        },
        {
            "title": "2. Work Eligibility & Logistics",
            "groups": [{"fields": [
                {"key": "authorized",       "label": "Authorized to work?",    "type": "select",
                 "options": ["Yes", "No"]},
                {"key": "visa_sponsorship",  "label": "Need visa sponsorship?", "type": "select",
                 "options": ["No", "Now", "Future"]},
                {"key": "remote_willing",    "label": "Willing to work remotely?","type": "select",
                 "options": ["Yes – fully remote", "Yes – hybrid", "No – onsite only", "Flexible"]},
                {"key": "relocate",          "label": "Willing to relocate?",   "type": "select",
                 "options": ["Yes", "No", "Maybe"]},
                {"key": "start_date",        "label": "Available start date",   "type": "text"},
            ]}],
        },
        {
            "title": "3. Work History",
            "groups": [
                {"label": "Position 1", "prefix": "work1_", "fields": [
                    {"key": "work1_title",   "label": "Job Title",       "type": "text"},
                    {"key": "work1_company", "label": "Company",         "type": "text"},
                    {"key": "work1_start",   "label": "Start Date",      "type": "text"},
                    {"key": "work1_end",     "label": "End Date",        "type": "text"},
                    {"key": "work1_manager", "label": "Manager Name",    "type": "text"},
                    {"key": "work1_duties",  "label": "Responsibilities","type": "textarea"},
                ]},
                {"label": "Position 2", "prefix": "work2_", "fields": [
                    {"key": "work2_title",   "label": "Job Title",       "type": "text"},
                    {"key": "work2_company", "label": "Company",         "type": "text"},
                    {"key": "work2_start",   "label": "Start Date",      "type": "text"},
                    {"key": "work2_end",     "label": "End Date",        "type": "text"},
                    {"key": "work2_manager", "label": "Manager Name",    "type": "text"},
                    {"key": "work2_duties",  "label": "Responsibilities","type": "textarea"},
                ]},
            ],
        },
        {
            "title": "4. Education",
            "groups": [
                {"label": "Degree 1", "fields": [
                    {"key": "edu1_school",  "label": "School",          "type": "text"},
                    {"key": "edu1_degree",  "label": "Degree / Major",  "type": "text"},
                    {"key": "edu1_grad",    "label": "Graduation Date", "type": "text"},
                    {"key": "edu1_gpa",     "label": "GPA (optional)",  "type": "text"},
                ]},
                {"label": "Degree 2", "fields": [
                    {"key": "edu2_school",  "label": "School",          "type": "text"},
                    {"key": "edu2_degree",  "label": "Degree / Major",  "type": "text"},
                    {"key": "edu2_grad",    "label": "Graduation Date", "type": "text"},
                    {"key": "edu2_gpa",     "label": "GPA (optional)",  "type": "text"},
                ]},
            ],
        },
        {
            "title": "5. Skills & Qualifications",
            "groups": [{"fields": [
                {"key": "tech_skills",    "label": "Technical Skills",    "type": "textarea"},
                {"key": "soft_skills",    "label": "Soft Skills",         "type": "textarea"},
                {"key": "certifications", "label": "Licenses / Certs",    "type": "textarea"},
            ]}],
        },
        {
            "title": "6. Screening Questions",
            "groups": [{"fields": [
                {"key": "why_company",   "label": "Why do you want to work here?",            "type": "textarea"},
                {"key": "project_desc",  "label": "Describe a relevant project or experience","type": "textarea"},
                {"key": "role_specific", "label": "Role-specific answer (if applicable)",     "type": "textarea"},
            ]}],
        },
        {
            "title": "7. Portfolio / Work Samples",
            "groups": [{"fields": [
                {"key": "portfolio_link1", "label": "Link 1 (GitHub / site)",    "type": "url"},
                {"key": "portfolio_link2", "label": "Link 2 (project / article)","type": "url"},
                {"key": "portfolio_notes", "label": "Notes on work samples",     "type": "textarea"},
            ]}],
        },
        {
            "title": "8. References",
            "groups": [
                {"label": "Reference 1", "fields": [
                    {"key": "ref1_name",  "label": "Name",         "type": "text"},
                    {"key": "ref1_title", "label": "Title",         "type": "text"},
                    {"key": "ref1_email", "label": "Email",         "type": "email"},
                    {"key": "ref1_phone", "label": "Phone",         "type": "tel"},
                ]},
                {"label": "Reference 2", "fields": [
                    {"key": "ref2_name",  "label": "Name",         "type": "text"},
                    {"key": "ref2_title", "label": "Title",         "type": "text"},
                    {"key": "ref2_email", "label": "Email",         "type": "email"},
                    {"key": "ref2_phone", "label": "Phone",         "type": "tel"},
                ]},
                {"label": "Reference 3", "fields": [
                    {"key": "ref3_name",  "label": "Name",         "type": "text"},
                    {"key": "ref3_title", "label": "Title",         "type": "text"},
                    {"key": "ref3_email", "label": "Email",         "type": "email"},
                    {"key": "ref3_phone", "label": "Phone",         "type": "tel"},
                ]},
            ],
        },
        {
            "title": "9. EEO Info (Optional)",
            "groups": [{"fields": [
                {"key": "gender",          "label": "Gender (optional)",         "type": "text"},
                {"key": "ethnicity",       "label": "Race / Ethnicity (optional)","type": "text"},
                {"key": "veteran_status",  "label": "Veteran status",            "type": "select",
                 "options": ["Prefer not to say", "Not a veteran", "Veteran", "Active duty"]},
                {"key": "disability",      "label": "Disability status",         "type": "select",
                 "options": ["Prefer not to say", "No disability", "Yes, disability"]},
            ]}],
        },
        {
            "title": "10. Background & Compliance",
            "groups": [{"fields": [
                {"key": "background_check", "label": "Consent to background check?","type": "select",
                 "options": ["Yes", "No"]},
                {"key": "criminal_history", "label": "Any criminal history to disclose?","type": "select",
                 "options": ["No", "Yes – will discuss"]},
                {"key": "drug_screening",   "label": "Drug screening acknowledgment","type": "select",
                 "options": ["Acknowledged", "Not applicable"]},
            ]}],
        },
        {
            "title": "11. Compensation Expectations",
            "groups": [{"fields": [
                {"key": "desired_salary",  "label": "Desired salary range",  "type": "text"},
                {"key": "current_salary",  "label": "Current salary (optional)","type": "text"},
                {"key": "comp_notes",      "label": "Compensation notes",    "type": "textarea"},
            ]}],
        },
        {
            "title": "12. Assessments",
            "groups": [{"fields": [
                {"key": "assessment_notes", "label": "Assessment experience / notes","type": "textarea"},
            ]}],
        },
    ]


@app.route("/api/profile/export/<fmt>")
def api_profile_export(fmt):
    if fmt not in ("pdf", "docx"):
        return jsonify({"error": "Format must be pdf or docx"}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({"error": "No profile saved yet"}), 404
    _ensure_profile_table()
    conn = sqlite3.connect(DB_PATH)
    row  = conn.execute("SELECT data FROM app_profile ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    if not row:
        return jsonify({"error": "No profile saved yet"}), 404
    profile = json.loads(row[0])

    if fmt == "pdf":
        if not _FPDF_OK:
            return jsonify({"error": "fpdf2 not installed"}), 500
        data     = _build_profile_pdf(profile)
        mimetype = "application/pdf"
        filename = "job_application_profile.pdf"
    else:
        if not _DOCX_OK:
            return jsonify({"error": "python-docx not installed"}), 500
        data     = _build_profile_docx(profile)
        mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        filename = "job_application_profile.docx"

    return Response(
        data,
        mimetype=mimetype,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ═══════════════════════════════════════════════════════════════════════════════
# HTML Template
# ═══════════════════════════════════════════════════════════════════════════════

HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1.0"/>
<title>JobAgent</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#0f1117;--surface:#1a1d27;--surface2:#21253a;
  --border:#2a2d3a;--text:#e2e8f0;--muted:#94a3b8;
  --accent:#6366f1;--accent2:#818cf8;
  --green:#10b981;--yellow:#f59e0b;--red:#ef4444;--purple:#8b5cf6;
  --radius:10px;
}
body{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;min-height:100vh}

/* ── Header ── */
header{
  background:var(--surface);border-bottom:1px solid var(--border);
  padding:12px 20px;display:flex;align-items:center;gap:14px;
  position:sticky;top:0;z-index:200;flex-wrap:wrap;
}
.logo{font-size:1.2rem;font-weight:700;color:var(--accent2);white-space:nowrap}
.logo span{color:var(--text)}
.hdr-stats{font-size:.8rem;color:var(--muted);white-space:nowrap}
.hdr-stats b{color:var(--text)}
.hdr-right{margin-left:auto;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.last-upd{font-size:.75rem;color:var(--muted);white-space:nowrap}

/* header buttons */
.hbtn{
  display:inline-flex;align-items:center;gap:6px;
  padding:7px 14px;border-radius:8px;font-size:.82rem;font-weight:600;
  cursor:pointer;border:1px solid transparent;transition:all .15s;white-space:nowrap;
}
.hbtn-outline{background:transparent;border-color:var(--border);color:var(--muted)}
.hbtn-outline:hover{border-color:var(--accent);color:var(--text)}
.hbtn-primary{background:var(--accent);color:#fff;border-color:var(--accent)}
.hbtn-primary:hover{background:var(--accent2)}
.hbtn-green{background:var(--green);color:#fff;border-color:var(--green)}
.hbtn-green:hover{filter:brightness(1.1)}
.hbtn-purple{background:var(--purple);color:#fff;border-color:var(--purple)}
.hbtn-purple:hover{filter:brightness(1.1)}
.hbtn:disabled{opacity:.5;cursor:not-allowed}
.hdr-limit-sel{padding:6px 8px;background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--muted);font-size:.8rem;outline:none;cursor:pointer;transition:border-color .15s}
.hdr-limit-sel:focus,.hdr-limit-sel:hover{border-color:var(--accent);color:var(--text)}
.spin{display:inline-block;animation:spin .7s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

/* ── Layout ── */
.layout{display:flex;max-width:1700px;margin:0 auto}

/* ── Sidebar ── */
.sidebar{
  width:250px;min-width:210px;padding:18px 14px;
  border-right:1px solid var(--border);
  position:sticky;top:53px;height:calc(100vh - 53px);overflow-y:auto;flex-shrink:0;
}
.sidebar::-webkit-scrollbar{width:3px}
.sidebar::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}
.fsec{margin-bottom:18px}
.fsec h3{font-size:.68rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:8px}
.search-wrap{position:relative}
.search-wrap input{width:100%;padding:7px 8px 7px 28px;background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--text);font-size:.83rem;outline:none;transition:border-color .15s}
.search-wrap input:focus{border-color:var(--accent)}
.search-wrap svg{position:absolute;left:8px;top:50%;transform:translateY(-50%);color:var(--muted);pointer-events:none}
.cblist{display:flex;flex-direction:column;gap:4px;max-height:200px;overflow-y:auto}
.cblist::-webkit-scrollbar{width:3px}
.cbitem{display:flex;align-items:center;gap:7px;cursor:pointer;padding:3px 5px;border-radius:6px;font-size:.8rem;transition:background .1s}
.cbitem:hover{background:var(--border)}
.cbitem input[type=checkbox]{accent-color:var(--accent);width:13px;height:13px}
.cdot{width:7px;height:7px;border-radius:50%;flex-shrink:0}
.date-btns{display:flex;flex-direction:column;gap:4px}
.dbtn{background:var(--bg);border:1px solid var(--border);color:var(--muted);padding:5px 9px;border-radius:6px;font-size:.8rem;cursor:pointer;text-align:left;transition:all .15s}
.dbtn:hover,.dbtn.active{border-color:var(--accent);color:var(--text);background:rgba(99,102,241,.12)}
.sort-sel{width:100%;padding:6px 8px;background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--text);font-size:.8rem;outline:none;cursor:pointer}
.sort-sel:focus{border-color:var(--accent)}
.score-row{display:flex;align-items:center;gap:8px;margin-top:6px}
.score-row label{font-size:.78rem;color:var(--muted);white-space:nowrap}
.score-row input[type=range]{flex:1;accent-color:var(--accent)}
.score-val{font-size:.78rem;color:var(--text);min-width:28px;text-align:right}
.clear-btn{width:100%;padding:8px;background:transparent;border:1px solid var(--red);color:var(--red);border-radius:8px;font-size:.8rem;cursor:pointer;transition:all .15s;margin-top:6px}
.clear-btn:hover{background:rgba(239,68,68,.1)}

/* ── Main ── */
.main{flex:1;padding:18px 20px;min-width:0}
.results-bar{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;font-size:.8rem;color:var(--muted)}
.results-bar b{color:var(--text)}

/* ── Job Cards ── */
.jobs-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
.job-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px;display:flex;flex-direction:column;gap:9px;transition:border-color .15s,transform .1s}
.job-card:hover{border-color:var(--accent);transform:translateY(-1px)}
.job-card.top-match{border-color:var(--green)!important}
.job-title a{font-size:.92rem;font-weight:600;color:var(--text);text-decoration:none;line-height:1.4}
.job-title a:hover{color:var(--accent2)}
.job-meta{display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.badge{display:inline-flex;align-items:center;gap:3px;padding:2px 7px;border-radius:20px;font-size:.7rem;font-weight:600;border:1px solid transparent}
.badge-src{background:rgba(99,102,241,.15);color:var(--accent2);border-color:rgba(99,102,241,.3)}
.badge-cat{color:#fff}
.badge-score{color:#fff;font-size:.72rem}
.job-date{font-size:.72rem;color:var(--muted);margin-left:auto}
.job-desc{font-size:.78rem;color:var(--muted);line-height:1.55;overflow:hidden;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical}
.match-reason{font-size:.72rem;color:var(--green);font-style:italic;border-top:1px solid var(--border);padding-top:6px;margin-top:2px}

/* ── Load more ── */
.load-more-wrap{text-align:center;margin-top:20px}
.lm-btn{padding:10px 28px;background:var(--accent);color:#fff;border:none;border-radius:var(--radius);font-size:.85rem;font-weight:600;cursor:pointer;transition:background .15s}
.lm-btn:hover{background:var(--accent2)}
.empty{text-align:center;padding:70px 20px;color:var(--muted)}
.empty h2{font-size:1.1rem;margin-bottom:7px}

/* ── Modals ── */
.overlay{position:fixed;inset:0;background:rgba(0,0,0,.7);z-index:500;display:flex;align-items:center;justify-content:center;padding:20px}
.modal{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:28px;width:100%;max-width:520px;position:relative}
.modal h2{font-size:1.1rem;margin-bottom:18px;color:var(--text)}
.modal-close{position:absolute;top:14px;right:16px;background:none;border:none;color:var(--muted);font-size:1.4rem;cursor:pointer;line-height:1}
.modal-close:hover{color:var(--text)}

/* Resume upload area */
.drop-zone{
  border:2px dashed var(--border);border-radius:10px;padding:36px 20px;
  text-align:center;cursor:pointer;transition:all .2s;margin-bottom:16px;
}
.drop-zone:hover,.drop-zone.drag-over{border-color:var(--accent);background:rgba(99,102,241,.06)}
.drop-zone p{color:var(--muted);font-size:.85rem;margin-top:8px}
.drop-zone strong{color:var(--text);font-size:.95rem}
.file-info{background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px 14px;font-size:.83rem;margin-bottom:14px;display:flex;align-items:center;justify-content:space-between}
.file-info .fname{color:var(--text);font-weight:600}
.file-info .fmeta{color:var(--muted);font-size:.75rem}
.rm-file{background:none;border:none;color:var(--red);cursor:pointer;font-size:.8rem;padding:2px 6px;border-radius:4px}
.rm-file:hover{background:rgba(239,68,68,.1)}
.modal-actions{display:flex;gap:10px;justify-content:flex-end;margin-top:6px}
.mbtn{padding:9px 20px;border-radius:8px;font-size:.85rem;font-weight:600;cursor:pointer;border:1px solid transparent;transition:all .15s}
.mbtn-cancel{background:transparent;border-color:var(--border);color:var(--muted)}
.mbtn-cancel:hover{border-color:var(--accent);color:var(--text)}
.mbtn-primary{background:var(--accent);color:#fff}
.mbtn-primary:hover{background:var(--accent2)}
.mbtn-primary:disabled{opacity:.5;cursor:not-allowed}

/* ── Progress panel ── */
.progress-panel{
  position:fixed;bottom:20px;right:20px;width:380px;max-height:400px;
  background:var(--surface);border:1px solid var(--border);border-radius:12px;
  box-shadow:0 8px 32px rgba(0,0,0,.5);z-index:300;display:none;
  flex-direction:column;overflow:hidden;
}
.pp-header{
  padding:12px 16px;border-bottom:1px solid var(--border);
  display:flex;align-items:center;justify-content:space-between;
}
.pp-title{font-size:.88rem;font-weight:700;color:var(--text)}
.pp-close{background:none;border:none;color:var(--muted);cursor:pointer;font-size:1rem;line-height:1}
.pp-close:hover{color:var(--text)}
.pp-bar-wrap{padding:10px 16px 0;background:var(--surface)}
.pp-bar{height:4px;background:var(--border);border-radius:2px;overflow:hidden}
.pp-fill{height:100%;background:var(--accent);border-radius:2px;transition:width .3s;width:0}
.pp-log{padding:10px 16px;overflow-y:auto;flex:1;display:flex;flex-direction:column;gap:3px}
.pp-log::-webkit-scrollbar{width:3px}
.pp-log::-webkit-scrollbar-thumb{background:var(--border)}
.pp-line{font-size:.75rem;color:var(--muted);line-height:1.4}
.pp-line.ok{color:var(--green)}
.pp-line.err{color:var(--red)}
.pp-line.info{color:var(--accent2)}
.pp-line.done{color:var(--yellow);font-weight:600}

@media(max-width:768px){
  .sidebar{display:none}
  .jobs-grid{grid-template-columns:1fr}
  .progress-panel{width:calc(100vw - 32px)}
}

/* ── Job Application Profile modal ── */
.prof-modal{max-width:760px;max-height:92vh;overflow-y:auto;padding:24px 28px}
.prof-modal::-webkit-scrollbar{width:4px}
.prof-modal::-webkit-scrollbar-thumb{background:var(--border);border-radius:2px}
.prof-tabs{display:flex;gap:4px;flex-wrap:wrap;margin-bottom:20px;border-bottom:1px solid var(--border);padding-bottom:10px}
.prof-tab{padding:5px 13px;border-radius:6px 6px 0 0;font-size:.77rem;font-weight:600;cursor:pointer;background:transparent;border:1px solid transparent;color:var(--muted);white-space:nowrap;transition:all .15s}
.prof-tab:hover{color:var(--text);background:var(--surface2)}
.prof-tab.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.prof-section{display:none}
.prof-section.active{display:block}
.prof-sec-title{font-size:.88rem;font-weight:700;color:var(--accent2);margin-bottom:14px}
.prof-group{margin-bottom:18px}
.prof-group-label{font-size:.7rem;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);margin-bottom:8px;padding:4px 8px;background:var(--bg);border-radius:4px;display:inline-block}
.prof-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.prof-grid.full{grid-template-columns:1fr}
.prof-field{display:flex;flex-direction:column;gap:4px}
.prof-field label{font-size:.73rem;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.prof-field input,.prof-field select,.prof-field textarea{padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:7px;color:var(--text);font-size:.82rem;outline:none;transition:border-color .15s;font-family:inherit;resize:vertical}
.prof-field input:focus,.prof-field select:focus,.prof-field textarea:focus{border-color:var(--accent)}
.prof-field textarea{min-height:72px}
.prof-actions{display:flex;gap:10px;align-items:center;justify-content:flex-end;margin-top:18px;padding-top:14px;border-top:1px solid var(--border);flex-wrap:wrap}
.prof-save-note{font-size:.75rem;color:var(--green);display:none}
.export-btns{display:flex;gap:7px}
.ebtn{padding:7px 14px;border-radius:7px;font-size:.8rem;font-weight:600;cursor:pointer;border:1px solid var(--border);background:var(--bg);color:var(--muted);transition:all .15s}
.ebtn:hover{border-color:var(--accent2);color:var(--text)}
.ebtn.pdf{border-color:#ef4444;color:#ef4444}
.ebtn.pdf:hover{background:rgba(239,68,68,.1)}
.ebtn.docx{border-color:#3b82f6;color:#3b82f6}
.ebtn.docx:hover{background:rgba(59,130,246,.1)}

</style>
</head>
<body>

<!-- ══════════════════════ HEADER ══════════════════════ -->
<header>
  <div class="logo">Job<span>Agent</span></div>
  <div class="hdr-stats"><b id="hdr-total">{{ total_jobs }}</b> jobs</div>
  <div class="hdr-right">
    <span class="last-upd" id="last-upd">Updated {{ last_updated }}</span>

    <!-- Refresh -->
    <select class="hdr-limit-sel" id="refresh-limit" title="Jobs per feed">
      <option value="25">25/feed</option>
      <option value="50">50/feed</option>
      <option value="100">100/feed</option>
      <option value="200">200/feed</option>
    </select>
    <button class="hbtn hbtn-outline" id="refresh-btn" onclick="startRefresh()">
      <span id="refresh-icon">⟳</span> Refresh Data
    </button>

    <!-- Resume -->
    <button class="hbtn hbtn-outline" id="resume-btn" onclick="openResumeModal()">
      {% if resume_info %}
        ✓ Resume: {{ resume_info.filename[:20] }}
      {% else %}
        ↑ Upload Resume
      {% endif %}
    </button>

    <!-- AI Match -->
    <button class="hbtn hbtn-purple" id="match-btn"
      {% if not resume_info %}style="display:none"{% endif %}
      onclick="startMatch()">
      <span id="match-icon">✦</span> Find AI Matches
    </button>

    <!-- Job Application Profile -->
    <button class="hbtn hbtn-outline" id="profile-btn" onclick="openProfileModal()">
      📋 Application Profile
    </button>

{% if has_scores %}
    <button class="hbtn hbtn-outline" style="font-size:.75rem" onclick="clearScores()">
      ✕ Clear Scores
    </button>
    {% endif %}
  </div>
</header>

<!-- ══════════════════════ LAYOUT ══════════════════════ -->
<div class="layout">

  <!-- ── Sidebar ── -->
  <aside class="sidebar">

    <div class="fsec">
      <h3>Search</h3>
      <div class="search-wrap">
        <svg width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
          <circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/>
        </svg>
        <input type="text" id="search-input" placeholder="Title, source, description…" autocomplete="off"/>
      </div>
    </div>

    <div class="fsec">
      <h3>Category</h3>
      <div class="cblist" id="cat-list">
        {% for cat,color in categories %}
        <label class="cbitem">
          <input type="checkbox" class="cat-filter" value="{{ cat }}"/>
          <span class="cdot" style="background:{{ color }}"></span>{{ cat }}
        </label>
        {% endfor %}
      </div>
    </div>

    <div class="fsec">
      <h3>Source</h3>
      <div class="cblist" id="src-list">
        {% for src in sources %}
        <label class="cbitem">
          <input type="checkbox" class="src-filter" value="{{ src }}"/>{{ src }}
        </label>
        {% endfor %}
      </div>
    </div>

    <div class="fsec">
      <h3>Date Range</h3>
      <div class="date-btns">
        <button class="dbtn active" data-days="0">All Time</button>
        <button class="dbtn" data-days="1">Today</button>
        <button class="dbtn" data-days="7">Last 7 Days</button>
        <button class="dbtn" data-days="30">Last 30 Days</button>
      </div>
    </div>

    <div class="fsec">
      <h3>Sort By</h3>
      <select class="sort-sel" id="sort-sel">
        <option value="newest">Newest First</option>
        <option value="oldest">Oldest First</option>
        <option value="source">Source A–Z</option>
        <option value="score">Best AI Match</option>
      </select>
    </div>

    <div class="fsec" id="score-filter-sec" style="{% if not has_scores %}display:none{% endif %}">
      <h3>Min Match Score</h3>
      <div class="score-row">
        <input type="range" id="score-range" min="0" max="100" value="0" oninput="onScoreRange(this)"/>
        <span class="score-val" id="score-val">0</span>
      </div>
    </div>

    <button class="clear-btn" onclick="clearFilters()">Clear All Filters</button>
  </aside>

  <!-- ── Main ── -->
  <main class="main">
    <div class="results-bar">
      <span>Showing <b id="vis-count">0</b> of <b id="fil-count">{{ total_jobs }}</b> jobs</span>
    </div>
    <div class="jobs-grid" id="jobs-grid"></div>
    <div class="load-more-wrap" id="lm-wrap" style="display:none">
      <button class="lm-btn" id="lm-btn" onclick="renderMore()">Load More</button>
    </div>
    <div class="empty" id="empty-state" style="display:none">
      <h2>No jobs found</h2><p>Try adjusting your filters or search query.</p>
    </div>
  </main>
</div>

<!-- ══════════════════════ RESUME MODAL ══════════════════════ -->
<div class="overlay" id="resume-overlay" style="display:none" onclick="if(event.target===this)closeResumeModal()">
  <div class="modal">
    <button class="modal-close" onclick="closeResumeModal()">×</button>
    <h2>Upload Your Resume</h2>

    <div class="drop-zone" id="drop-zone"
         onclick="document.getElementById('file-input').click()"
         ondragover="event.preventDefault();this.classList.add('drag-over')"
         ondragleave="this.classList.remove('drag-over')"
         ondrop="handleDrop(event)">
      <div style="font-size:2rem">📄</div>
      <strong>Click or drag & drop your resume</strong>
      <p>PDF, DOCX, or TXT — AI will match jobs to your skills</p>
    </div>
    <input type="file" id="file-input" accept=".pdf,.docx,.txt,.md" style="display:none" onchange="handleFile(this.files[0])"/>

    <div id="file-info-wrap" style="display:none">
      <div class="file-info">
        <div>
          <div class="fname" id="fi-name"></div>
          <div class="fmeta" id="fi-meta"></div>
        </div>
        <button class="rm-file" onclick="clearSelectedFile()">Remove</button>
      </div>
    </div>

    {% if resume_info %}
    <div style="font-size:.8rem;color:var(--muted);margin-bottom:14px">
      Currently loaded: <b style="color:var(--text)">{{ resume_info.filename }}</b>
      — uploaded {{ resume_info.uploaded_at[:10] }}
      <button onclick="deleteResume()" style="margin-left:8px;background:none;border:none;color:var(--red);cursor:pointer;font-size:.78rem">Remove</button>
    </div>
    {% endif %}

    <div id="upload-status" style="font-size:.8rem;color:var(--green);margin-bottom:10px;display:none"></div>

    <div class="modal-actions">
      <button class="mbtn mbtn-cancel" onclick="closeResumeModal()">Cancel</button>
      <button class="mbtn mbtn-primary" id="upload-btn" onclick="uploadResume()" disabled>Upload & Save</button>
    </div>
  </div>
</div>

<!-- ══════════════════════ JOB APPLICATION PROFILE MODAL ══════════════════════ -->
<div class="overlay" id="prof-overlay" style="display:none" onclick="if(event.target===this)closeProfileModal()">
  <div class="modal prof-modal">
    <button class="modal-close" onclick="closeProfileModal()">×</button>
    <h2>📋 Job Application Profile</h2>
    <p style="font-size:.78rem;color:var(--muted);margin-bottom:14px">
      Fill in the info companies ask for <em>beyond</em> your resume. Save once — export any time as PDF or Word.
    </p>

    <!-- Tab bar (built by JS) -->
    <div class="prof-tabs" id="prof-tabs"></div>

    <!-- Section panels (built by JS) -->
    <div id="prof-sections"></div>

    <div class="prof-actions">
      <span class="prof-save-note" id="prof-save-note">✓ Saved!</span>
      <div class="export-btns">
        <button class="ebtn pdf" onclick="exportProfile('pdf')">⬇ Download PDF</button>
        <button class="ebtn docx" onclick="exportProfile('docx')">⬇ Download Word</button>
      </div>
      <button class="mbtn mbtn-cancel" onclick="closeProfileModal()">Close</button>
      <button class="mbtn mbtn-primary" onclick="saveProfile()">💾 Save Profile</button>
    </div>
  </div>
</div>

<!-- ══════════════════════ PROGRESS PANEL ══════════════════════ -->
<div class="progress-panel" id="progress-panel">
  <div class="pp-header">
    <span class="pp-title" id="pp-title">Refreshing…</span>
    <button class="pp-close" onclick="document.getElementById('progress-panel').style.display='none'">×</button>
  </div>
  <div class="pp-bar-wrap">
    <div class="pp-bar"><div class="pp-fill" id="pp-fill"></div></div>
  </div>
  <div class="pp-log" id="pp-log"></div>
</div>

<!-- ══════════════════════ JS ══════════════════════ -->
<script>
// ── Data ──────────────────────────────────────────────────────────────────────
let ALL_JOBS    = {{ jobs_json | safe }};
let HAS_SCORES  = {{ 'true' if has_scores else 'false' }};
const PAGE_SIZE = 200;
const CAT_COLORS= {{ cat_colors_json | safe }};

let filtered     = [];
let visibleCount = 0;
let selectedFile = null;

// ── Score color ───────────────────────────────────────────────────────────────
function scoreColor(s){
  if(s===null||s===undefined) return '#6b7280';
  if(s>=80) return '#10b981';
  if(s>=60) return '#f59e0b';
  if(s>=40) return '#6366f1';
  return '#6b7280';
}

// ── Helpers ───────────────────────────────────────────────────────────────────
function timeAgo(iso){
  if(!iso) return 'Unknown';
  const dt=new Date(iso), diff=(Date.now()-dt)/1000;
  if(diff<60)    return 'just now';
  if(diff<3600)  {const m=Math.floor(diff/60);   return `${m}m ago`;}
  if(diff<86400) {const h=Math.floor(diff/3600);  return `${h}h ago`;}
  const d=Math.floor(diff/86400);
  if(d<30)  return `${d}d ago`;
  if(d<365) return `${Math.floor(d/30)}mo ago`;
  return `${Math.floor(d/365)}y ago`;
}
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;')}

// ── Card rendering ─────────────────────────────────────────────────────────────
function renderCard(job){
  const desc  = (job.description||'').slice(0,200)+(job.description?.length>200?'…':'');
  const color = CAT_COLORS[(job.category||'general').toLowerCase()]||'#6b7280';
  const isTop = job.match_score!=null && job.match_score>=75;
  const scoreBadge = job.match_score!=null
    ? `<span class="badge badge-score" style="background:${scoreColor(job.match_score)}">${job.match_score}% match</span>`
    : '';
  const reason = (job.match_reason && job.match_reason!=='Keyword match')
    ? `<div class="match-reason">✦ ${esc(job.match_reason)}</div>` : '';
  return `
  <div class="job-card${isTop?' top-match':''}" data-url="${esc(job.url)}">
    <div class="job-title"><a href="${esc(job.url)}" target="_blank" rel="noopener">${esc(job.title)}</a></div>
    <div class="job-meta">
      <span class="badge badge-src">${esc(job.source)}</span>
      <span class="badge badge-cat" style="background:${color}">${esc(job.category)}</span>
      ${scoreBadge}
      <span class="job-date">${timeAgo(job.published_date)}</span>
    </div>
    ${desc?`<div class="job-desc">${esc(desc)}</div>`:''}
    ${reason}
  </div>`;
}

// ── Filter & render ───────────────────────────────────────────────────────────
function getFilters(){
  return {
    q:    document.getElementById('search-input').value.trim().toLowerCase(),
    cats: [...document.querySelectorAll('.cat-filter:checked')].map(e=>e.value.toLowerCase()),
    srcs: [...document.querySelectorAll('.src-filter:checked')].map(e=>e.value.toLowerCase()),
    days: parseInt(document.querySelector('.dbtn.active')?.dataset.days||'0'),
    sort: document.getElementById('sort-sel').value,
    minScore: parseInt(document.getElementById('score-range').value||'0'),
  };
}

function applyFilters(){
  const {q,cats,srcs,days,sort,minScore}=getFilters();
  const cutoff=days>0?Date.now()-days*86400*1000:0;
  filtered=ALL_JOBS.filter(j=>{
    if(q){const hay=`${j.title} ${j.description} ${j.source} ${j.feed_name}`.toLowerCase();if(!hay.includes(q))return false}
    if(cats.length&&!cats.includes((j.category||'').toLowerCase()))return false;
    if(srcs.length&&!srcs.includes((j.source||'').toLowerCase()))return false;
    if(cutoff){const t=new Date(j.published_date).getTime();if(!t||t<cutoff)return false}
    if(minScore>0&&(j.match_score==null||j.match_score<minScore))return false;
    return true;
  });
  filtered.sort((a,b)=>{
    if(sort==='newest') return new Date(b.published_date)-new Date(a.published_date);
    if(sort==='oldest') return new Date(a.published_date)-new Date(b.published_date);
    if(sort==='score')  return (b.match_score??-1)-(a.match_score??-1);
    return (a.source||'').localeCompare(b.source||'');
  });
  visibleCount=0;
  document.getElementById('jobs-grid').innerHTML='';
  document.getElementById('fil-count').textContent=filtered.length;
  renderMore();
}

function renderMore(){
  const grid=document.getElementById('jobs-grid');
  const chunk=filtered.slice(visibleCount,visibleCount+PAGE_SIZE);
  grid.insertAdjacentHTML('beforeend',chunk.map(renderCard).join(''));
  visibleCount+=chunk.length;
  document.getElementById('vis-count').textContent=visibleCount;
  document.getElementById('lm-wrap').style.display=visibleCount<filtered.length?'block':'none';
  document.getElementById('empty-state').style.display=filtered.length===0?'block':'none';
}

// ── Events ────────────────────────────────────────────────────────────────────
let _st;
document.getElementById('search-input').addEventListener('input',()=>{clearTimeout(_st);_st=setTimeout(applyFilters,180)});
document.querySelectorAll('.cat-filter,.src-filter').forEach(el=>el.addEventListener('change',applyFilters));
document.querySelectorAll('.dbtn').forEach(btn=>btn.addEventListener('click',()=>{
  document.querySelectorAll('.dbtn').forEach(b=>b.classList.remove('active'));
  btn.classList.add('active');applyFilters();
}));
document.getElementById('sort-sel').addEventListener('change',applyFilters);
function onScoreRange(el){document.getElementById('score-val').textContent=el.value;applyFilters()}
function clearFilters(){
  document.getElementById('search-input').value='';
  document.querySelectorAll('.cat-filter,.src-filter').forEach(e=>e.checked=false);
  document.querySelectorAll('.dbtn').forEach(b=>b.classList.remove('active'));
  document.querySelector('.dbtn[data-days="0"]').classList.add('active');
  document.getElementById('sort-sel').value='newest';
  document.getElementById('score-range').value=0;
  document.getElementById('score-val').textContent='0';
  applyFilters();
}

// ── Progress panel ────────────────────────────────────────────────────────────
function ppShow(title){
  const p=document.getElementById('progress-panel');
  p.style.display='flex';
  document.getElementById('pp-title').textContent=title;
  document.getElementById('pp-log').innerHTML='';
  document.getElementById('pp-fill').style.width='0';
}
function ppLog(msg,cls=''){
  const log=document.getElementById('pp-log');
  const div=document.createElement('div');
  div.className='pp-line'+(cls?' '+cls:'');
  div.textContent=msg;
  log.appendChild(div);
  log.scrollTop=log.scrollHeight;
}
function ppFill(pct){document.getElementById('pp-fill').style.width=pct+'%'}

// ── Refresh ───────────────────────────────────────────────────────────────────
function startRefresh(){
  const btn=document.getElementById('refresh-btn');
  const maxJobs=parseInt(document.getElementById('refresh-limit').value||'25');
  btn.disabled=true;
  document.getElementById('refresh-icon').className='spin';
  ppShow(`Refreshing RSS feeds (${maxJobs}/feed)…`);

  fetch('/api/refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({max_jobs:maxJobs})}).then(r=>r.json()).then(d=>{
    if(d.error){ppLog('Error: '+d.error,'err');btn.disabled=false;document.getElementById('refresh-icon').className='';return}
    const es=new EventSource('/api/refresh/stream');
    es.onmessage=e=>{
      const msg=JSON.parse(e.data);
      if(msg.type==='heartbeat') return;
      if(msg.type==='start'){ppLog(`Found ${msg.data.total} feeds — fetching up to ${msg.data.max_jobs} jobs each`,'info')}
      else if(msg.type==='feed'){
        const d=msg.data;
        const pct=Math.round((d.index/d.total)*100);
        ppFill(pct);
        document.getElementById('pp-title').textContent=`Fetching feeds… ${d.index}/${d.total}`;
        if(d.status==='ok') ppLog(`[${d.index}/${d.total}] ${d.feed} → ${d.count} jobs`,'ok');
        else                ppLog(`[${d.index}/${d.total}] ${d.feed} FAILED`,'err');
      }
      else if(msg.type==='done'){
        const s=msg.data;
        ppFill(100);
        ppLog(`Done! ${s.succeeded}/${s.attempted} feeds • ${s.jobs} jobs stored`,'done');
        document.getElementById('pp-title').textContent='Refresh complete ✓';
        btn.disabled=false;
        document.getElementById('refresh-icon').className='';
        es.close();
        // Reload page to show fresh data
        setTimeout(()=>location.reload(),1500);
      }
      else if(msg.type==='close'||msg.type==='error'){
        btn.disabled=false;
        document.getElementById('refresh-icon').className='';
        es.close();
        if(msg.type==='error') ppLog('Error: '+msg.msg,'err');
      }
    };
    es.onerror=()=>{es.close();btn.disabled=false;document.getElementById('refresh-icon').className=''};
  });
}

// ── Resume modal ──────────────────────────────────────────────────────────────
function openResumeModal(){document.getElementById('resume-overlay').style.display='flex'}
function closeResumeModal(){document.getElementById('resume-overlay').style.display='none';clearSelectedFile()}
function handleDrop(e){
  e.preventDefault();
  document.getElementById('drop-zone').classList.remove('drag-over');
  const f=e.dataTransfer.files[0];
  if(f) handleFile(f);
}
function handleFile(f){
  if(!f) return;
  const allowed=['.pdf','.docx','.txt','.md'];
  const ok=allowed.some(ext=>f.name.toLowerCase().endsWith(ext));
  if(!ok){alert('Please upload a PDF, DOCX, or TXT file.');return}
  selectedFile=f;
  document.getElementById('file-info-wrap').style.display='block';
  document.getElementById('fi-name').textContent=f.name;
  document.getElementById('fi-meta').textContent=`${(f.size/1024).toFixed(1)} KB`;
  document.getElementById('upload-btn').disabled=false;
  document.getElementById('upload-status').style.display='none';
}
function clearSelectedFile(){
  selectedFile=null;
  document.getElementById('file-info-wrap').style.display='none';
  document.getElementById('upload-btn').disabled=true;
  document.getElementById('file-input').value='';
}
function uploadResume(){
  if(!selectedFile) return;
  const btn=document.getElementById('upload-btn');
  btn.disabled=true;btn.textContent='Uploading…';
  const fd=new FormData();
  fd.append('file',selectedFile);
  fetch('/api/resume',{method:'POST',body:fd}).then(r=>r.json()).then(d=>{
    if(d.error){
      const st=document.getElementById('upload-status');
      st.style.display='block';st.style.color='var(--red)';st.textContent='Error: '+d.error;
      btn.disabled=false;btn.textContent='Upload & Save';
    } else {
      const st=document.getElementById('upload-status');
      st.style.display='block';st.style.color='var(--green)';
      st.textContent=`✓ Uploaded! Extracted ${d.chars.toLocaleString()} characters.`;
      btn.textContent='Saved!';
      setTimeout(()=>location.reload(),1200);
    }
  }).catch(()=>{btn.disabled=false;btn.textContent='Upload & Save'});
}
function deleteResume(){
  if(!confirm('Remove resume and clear all match scores?')) return;
  fetch('/api/resume',{method:'DELETE'}).then(()=>location.reload());
}
function clearScores(){
  if(!confirm('Clear all AI match scores?')) return;
  fetch('/api/match/clear',{method:'POST'}).then(()=>location.reload());
}

// ── AI Matching ───────────────────────────────────────────────────────────────
function startMatch(){
  const btn=document.getElementById('match-btn');
  btn.disabled=true;
  document.getElementById('match-icon').className='spin';
  ppShow('AI Job Matching…');

  fetch('/api/match',{method:'POST'}).then(r=>r.json()).then(d=>{
    if(d.error){
      ppLog('Error: '+d.error,'err');
      btn.disabled=false;
      document.getElementById('match-icon').className='';
      return;
    }
    const es=new EventSource('/api/match/stream');
    es.onmessage=e=>{
      const msg=JSON.parse(e.data);
      if(msg.type==='heartbeat') return;
      if(msg.type==='status')      {ppLog(msg.msg,'info')}
      else if(msg.type==='profile'){ppLog(msg.msg,'info')}
      else if(msg.type==='keyword_done'){ppLog(msg.msg,'ok')}
      else if(msg.type==='batch'){
        ppFill(Math.round((msg.batch/msg.total)*100));
        document.getElementById('pp-title').textContent=`AI Scoring… batch ${msg.batch}/${msg.total}`;
        ppLog(msg.msg,'info');
        // Live-update scores on existing cards
        fetchAndApplyScores();
      }
      else if(msg.type==='done'){
        ppFill(100);
        ppLog(msg.msg,'done');
        document.getElementById('pp-title').textContent='AI Matching complete ✓';
        btn.disabled=false;
        document.getElementById('match-icon').className='';
        es.close();
        // Final reload for full refresh with scores
        setTimeout(()=>location.reload(),1800);
      }
      else if(msg.type==='error'){
        ppLog('Error: '+msg.msg,'err');
        btn.disabled=false;
        document.getElementById('match-icon').className='';
        es.close();
      }
    };
    es.onerror=()=>{es.close();btn.disabled=false;document.getElementById('match-icon').className=''};
  });
}

function fetchAndApplyScores(){
  fetch('/api/match/scores').then(r=>r.json()).then(scores=>{
    const map={};
    scores.forEach(s=>{map[s.url]={score:s.match_score,reason:s.match_reason}});
    // Patch ALL_JOBS in memory
    ALL_JOBS.forEach(j=>{
      if(map[j.url]){j.match_score=map[j.url].score;j.match_reason=map[j.url].reason}
    });
    // Show score filter
    document.getElementById('score-filter-sec').style.display='';
    // Re-render
    applyFilters();
  });
}

// ── Job Application Profile ───────────────────────────────────────────────────
const PROF_SECTIONS = [
  { id:'s1', tab:'Personal Info', title:'1. Basic Personal Info',
    groups:[{fields:[
      {key:'full_name',  label:'Full Name',          type:'text'},
      {key:'email',      label:'Email Address',       type:'email'},
      {key:'phone',      label:'Phone Number',        type:'tel'},
      {key:'city',       label:'City',                type:'text'},
      {key:'state',      label:'State / Province',    type:'text'},
      {key:'country',    label:'Country',             type:'text'},
      {key:'linkedin',   label:'LinkedIn URL',        type:'url'},
      {key:'portfolio',  label:'Portfolio / Website', type:'url'},
      {key:'github',     label:'GitHub URL',          type:'url'},
    ]}]
  },
  { id:'s2', tab:'Eligibility', title:'2. Work Eligibility & Logistics',
    groups:[{fields:[
      {key:'authorized',      label:'Authorized to work?',     type:'select', options:['Yes','No']},
      {key:'visa_sponsorship', label:'Need visa sponsorship?', type:'select', options:['No','Now','Future']},
      {key:'remote_willing',  label:'Remote / hybrid?',        type:'select', options:['Yes – fully remote','Yes – hybrid','No – onsite only','Flexible']},
      {key:'relocate',        label:'Willing to relocate?',    type:'select', options:['Yes','No','Maybe']},
      {key:'start_date',      label:'Available start date',    type:'text'},
    ]}]
  },
  { id:'s3', tab:'Work History', title:'3. Work History',
    groups:[
      {label:'Position 1', fields:[
        {key:'work1_title',   label:'Job Title',        type:'text'},
        {key:'work1_company', label:'Company',          type:'text'},
        {key:'work1_start',   label:'Start Date',       type:'text'},
        {key:'work1_end',     label:'End Date',         type:'text'},
        {key:'work1_manager', label:'Manager Name',     type:'text'},
        {key:'work1_duties',  label:'Responsibilities', type:'textarea', full:true},
      ]},
      {label:'Position 2', fields:[
        {key:'work2_title',   label:'Job Title',        type:'text'},
        {key:'work2_company', label:'Company',          type:'text'},
        {key:'work2_start',   label:'Start Date',       type:'text'},
        {key:'work2_end',     label:'End Date',         type:'text'},
        {key:'work2_manager', label:'Manager Name',     type:'text'},
        {key:'work2_duties',  label:'Responsibilities', type:'textarea', full:true},
      ]},
    ]
  },
  { id:'s4', tab:'Education', title:'4. Education',
    groups:[
      {label:'Degree 1', fields:[
        {key:'edu1_school', label:'School',          type:'text'},
        {key:'edu1_degree', label:'Degree / Major',  type:'text'},
        {key:'edu1_grad',   label:'Graduation Date', type:'text'},
        {key:'edu1_gpa',    label:'GPA (optional)',  type:'text'},
      ]},
      {label:'Degree 2', fields:[
        {key:'edu2_school', label:'School',          type:'text'},
        {key:'edu2_degree', label:'Degree / Major',  type:'text'},
        {key:'edu2_grad',   label:'Graduation Date', type:'text'},
        {key:'edu2_gpa',    label:'GPA (optional)',  type:'text'},
      ]},
    ]
  },
  { id:'s5', tab:'Skills', title:'5. Skills & Qualifications',
    groups:[{fields:[
      {key:'tech_skills',    label:'Technical Skills (tools, languages)',  type:'textarea', full:true},
      {key:'soft_skills',    label:'Soft Skills',                          type:'textarea', full:true},
      {key:'certifications', label:'Licenses / Certifications',            type:'textarea', full:true},
    ]}]
  },
  { id:'s6', tab:'Screening', title:'6. Screening Questions',
    groups:[{fields:[
      {key:'why_company',   label:'Why do you want to work here?',             type:'textarea', full:true},
      {key:'project_desc',  label:'Describe a relevant project or experience', type:'textarea', full:true},
      {key:'role_specific', label:'Role-specific answer (if applicable)',      type:'textarea', full:true},
    ]}]
  },
  { id:'s7', tab:'Portfolio', title:'7. Portfolio / Work Samples',
    groups:[{fields:[
      {key:'portfolio_link1', label:'Link 1 (GitHub / personal site)',  type:'url'},
      {key:'portfolio_link2', label:'Link 2 (project / article)',       type:'url'},
      {key:'portfolio_notes', label:'Notes on work samples',            type:'textarea', full:true},
    ]}]
  },
  { id:'s8', tab:'References', title:'8. References',
    groups:[
      {label:'Reference 1', fields:[
        {key:'ref1_name',  label:'Name',  type:'text'},
        {key:'ref1_title', label:'Title', type:'text'},
        {key:'ref1_email', label:'Email', type:'email'},
        {key:'ref1_phone', label:'Phone', type:'tel'},
      ]},
      {label:'Reference 2', fields:[
        {key:'ref2_name',  label:'Name',  type:'text'},
        {key:'ref2_title', label:'Title', type:'text'},
        {key:'ref2_email', label:'Email', type:'email'},
        {key:'ref2_phone', label:'Phone', type:'tel'},
      ]},
      {label:'Reference 3', fields:[
        {key:'ref3_name',  label:'Name',  type:'text'},
        {key:'ref3_title', label:'Title', type:'text'},
        {key:'ref3_email', label:'Email', type:'email'},
        {key:'ref3_phone', label:'Phone', type:'tel'},
      ]},
    ]
  },
  { id:'s9', tab:'EEO (Optional)', title:'9. Equal Employment Opportunity (Optional)',
    groups:[{fields:[
      {key:'gender',         label:'Gender (optional)',          type:'text'},
      {key:'ethnicity',      label:'Race / Ethnicity (optional)',type:'text'},
      {key:'veteran_status', label:'Veteran Status',             type:'select',
       options:['Prefer not to say','Not a veteran','Veteran','Active duty']},
      {key:'disability',     label:'Disability Status',          type:'select',
       options:['Prefer not to say','No disability','Yes, disability']},
    ]}]
  },
  { id:'s10', tab:'Compliance', title:'10. Background & Compliance',
    groups:[{fields:[
      {key:'background_check', label:'Consent to background check?',      type:'select', options:['Yes','No']},
      {key:'criminal_history', label:'Any criminal history to disclose?', type:'select', options:['No','Yes – will discuss']},
      {key:'drug_screening',   label:'Drug screening acknowledgment',      type:'select', options:['Acknowledged','Not applicable']},
    ]}]
  },
  { id:'s11', tab:'Compensation', title:'11. Compensation Expectations',
    groups:[{fields:[
      {key:'desired_salary', label:'Desired Salary Range',       type:'text'},
      {key:'current_salary', label:'Current Salary (optional)',  type:'text'},
      {key:'comp_notes',     label:'Compensation Notes',         type:'textarea', full:true},
    ]}]
  },
  { id:'s12', tab:'Assessments', title:'12. Assessments',
    groups:[{fields:[
      {key:'assessment_notes', label:'Assessment experience / notes', type:'textarea', full:true},
    ]}]
  },
];

let _profBuilt = false;
let _profData  = {};

function _buildProfileUI(){
  if(_profBuilt) return;
  _profBuilt = true;

  const tabsEl = document.getElementById('prof-tabs');
  const secsEl = document.getElementById('prof-sections');

  PROF_SECTIONS.forEach((sec, idx) => {
    // Tab
    const tab = document.createElement('button');
    tab.className = 'prof-tab' + (idx===0?' active':'');
    tab.textContent = sec.tab;
    tab.dataset.sec = sec.id;
    tab.onclick = () => {
      document.querySelectorAll('.prof-tab').forEach(t=>t.classList.remove('active'));
      document.querySelectorAll('.prof-section').forEach(s=>s.classList.remove('active'));
      tab.classList.add('active');
      document.getElementById(sec.id).classList.add('active');
    };
    tabsEl.appendChild(tab);

    // Section panel
    const panel = document.createElement('div');
    panel.className = 'prof-section' + (idx===0?' active':'');
    panel.id = sec.id;

    let html = `<div class="prof-sec-title">${sec.title}</div>`;
    sec.groups.forEach(grp => {
      if(grp.label) html += `<div class="prof-group"><span class="prof-group-label">${grp.label}</span>`;
      else html += `<div class="prof-group">`;
      html += `<div class="prof-grid${grp.fields.every(f=>f.full)?'':''}" style="display:grid;grid-template-columns:1fr 1fr;gap:10px">`;
      grp.fields.forEach(f => {
        const isFullWidth = f.full || f.type==='textarea';
        html += `<div class="prof-field" style="${isFullWidth?'grid-column:1/-1':''}">`;
        html += `<label for="pf_${f.key}">${f.label}</label>`;
        if(f.type==='textarea'){
          html += `<textarea id="pf_${f.key}" placeholder="${f.label}…"></textarea>`;
        } else if(f.type==='select'){
          html += `<select id="pf_${f.key}">`;
          f.options.forEach(o => html += `<option value="${esc(o)}">${esc(o)}</option>`);
          html += `</select>`;
        } else {
          html += `<input type="${f.type}" id="pf_${f.key}" placeholder="${f.label}…"/>`;
        }
        html += `</div>`;
      });
      html += `</div></div>`;
    });
    panel.innerHTML = html;
    secsEl.appendChild(panel);
  });
}

function _collectAllFields(){
  const data = {};
  PROF_SECTIONS.forEach(sec => {
    sec.groups.forEach(grp => {
      grp.fields.forEach(f => {
        const el = document.getElementById('pf_'+f.key);
        if(el) data[f.key] = el.value;
      });
    });
  });
  return data;
}

function _populateFields(data){
  PROF_SECTIONS.forEach(sec => {
    sec.groups.forEach(grp => {
      grp.fields.forEach(f => {
        const el = document.getElementById('pf_'+f.key);
        if(el && data[f.key] !== undefined) el.value = data[f.key];
      });
    });
  });
}

function openProfileModal(){
  _buildProfileUI();
  // Load saved profile from server
  fetch('/api/profile').then(r=>r.json()).then(d=>{
    if(d.profile) _populateFields(d.profile);
  }).catch(()=>{});
  document.getElementById('prof-overlay').style.display='flex';
}

function closeProfileModal(){
  document.getElementById('prof-overlay').style.display='none';
}

function saveProfile(){
  const data = _collectAllFields();
  fetch('/api/profile',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(data),
  }).then(r=>r.json()).then(d=>{
    const note = document.getElementById('prof-save-note');
    note.style.display='inline';
    setTimeout(()=>note.style.display='none', 2500);
  }).catch(err=>alert('Save failed: '+err));
}

function exportProfile(fmt){
  // Save first, then download
  const data = _collectAllFields();
  fetch('/api/profile',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(data),
  }).then(()=>{
    window.location.href = `/api/profile/export/${fmt}`;
  }).catch(()=>{
    window.location.href = `/api/profile/export/${fmt}`;
  });
}

// ── Init ──────────────────────────────────────────────────────────────────────
applyFilters();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    ensure_schema()
    print("Starting JobAgent dashboard at http://localhost:5000")
    app.run(debug=False, host="0.0.0.0", port=5000, threaded=True)
