"""Export top Resume Matcher results into the career_op database.

career_op/career_op.db (not tracked by git) is the hand-off file that Career Ops reads to run its AI
evaluation. A job is stored once: re-exporting it, or exporting another posting with the same
URL or the same company + title + description, is skipped so it is never evaluated (and paid for) twice.
"""
import hashlib
import json
import re
import sqlite3
from pathlib import Path

CAREER_OP_DIR = Path(__file__).resolve().parent.parent / "career_op"
CAREER_OP_DB = CAREER_OP_DIR / "career_op.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS career_op_jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    job_posting_id      INTEGER NOT NULL UNIQUE,
    job_url             TEXT UNIQUE,
    content_hash        TEXT NOT NULL UNIQUE,
    company             TEXT,
    job_title           TEXT NOT NULL,
    job_description     TEXT NOT NULL,
    job_created_at      TEXT,
    metadata            TEXT NOT NULL,
    locations           TEXT NOT NULL,
    weighted_score      REAL,
    candidate_profile   TEXT,
    exported_at         TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ai_evaluation_score REAL
);
"""


def content_hash(company, title, description):
    """Same company, title and description text means the same posting, whatever its id or URL."""
    parts = [re.sub(r"\s+", " ", (value or "")).strip().lower() for value in (company, title, description)]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def connect():
    CAREER_OP_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(CAREER_OP_DB, timeout=30)
    conn.executescript(SCHEMA)
    return conn


def job_row(job, candidate):
    metadata = {
        "ats_vendor": job.get("ats_vendor"),
        "employment_type": job.get("employment_type"),
        "remote": job.get("job_remote"),
        "compensation": job.get("compensation_summary"),
        "published_date": job.get("published_date"),
        "last_scanned": job.get("last_scanned"),
        "job_url": job.get("job_url"),
        "degrees_mentioned": job.get("degrees_mentioned", []),
        "posting_ids": [job["id"]] + [p["id"] for p in job.get("postings", []) if p["id"] != job["id"]],
        "scores": {
            "title": job.get("title_score"),
            "work_experience": job.get("cluster_score"),
            "activities": job.get("activity_score"),
            "degrees": job.get("qualification_score"),
        },
    }
    return (
        job["id"], job.get("job_url") or None,
        content_hash(job.get("company"), job.get("title"), job.get("description")),
        job.get("company"), job.get("title") or "", job.get("description") or "",
        job.get("created_at"), json.dumps(metadata), json.dumps(job.get("locations", [])),
        job.get("score"), candidate,
    )


def export_jobs(jobs, candidate):
    """Insert jobs not already stored. Returns how many were added and how many were skipped as duplicates."""
    added = 0
    with connect() as conn:
        for job in jobs:
            cursor = conn.execute(
                """INSERT OR IGNORE INTO career_op_jobs
                   (job_posting_id, job_url, content_hash, company, job_title, job_description,
                    job_created_at, metadata, locations, weighted_score, candidate_profile)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                job_row(job, candidate),
            )
            added += cursor.rowcount
        total = conn.execute("SELECT COUNT(*) FROM career_op_jobs").fetchone()[0]
    conn.close()
    return {"added": added, "skipped": len(jobs) - added, "total_in_database": total}
