"""Flag which degrees each job description mentions, and score a candidate's degrees against them.

Run `python -m Resume_Matcher.degree_parser` to parse postings that have no
job_posting_metadata row yet (`--rebuild` re-parses everything).
"""
import argparse
import html
import re
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATABASE_PATH = PROJECT_ROOT / "The_Database" / "job_data.db"
SCHEMA_PATH = PROJECT_ROOT / "The_Database" / "sql_code" / "Table_Create.sql"

# Lowest to highest.
DEGREE_LEVELS = ("high_school", "associate", "bachelors", "masters", "doctorate")
DEGREE_LABELS = {
    "high_school": "High school",
    "associate": "Associate's",
    "bachelors": "Bachelor's",
    "masters": "Master's",
    "doctorate": "PhD / doctorate",
}
DEGREE_COLUMNS = {level: f"mentions_{level}" for level in DEGREE_LEVELS}

# Case-insensitive phrases.
_PHRASES = {
    "high_school": (
        r"\bhigh[ -]?school (?:diploma|graduate|degree|education|equivalent|or (?:ged|equivalent))\b",
        r"\bgeneral (?:education|equivalency) (?:diploma|degree)\b",
    ),
    "associate": (
        r"\bassociate(?:'s|s)?(?: of [a-z]+(?: [a-z]+)?)? degree\b",
        r"\bassociate(?:'s|s)? of (?:arts|science|applied science)\b",
    ),
    "bachelors": (
        r"\bbachelor(?:'s|s)?\b",
        r"\bbaccalaureate\b",
        r"\bundergraduate degree\b",
        r"\b(?:four|4)[ -]year (?:college )?degree\b",
    ),
    "masters": (
        r"\bmaster(?:'s|s)\b",
        r"\bmaster (?:degree|of (?:science|arts|business|engineering|fine|public|social|education|laws|library|architecture|accountancy|accounting|finance|healthcare|information)\b)",
        r"\bgraduate degree\b",
    ),
    "doctorate": (
        r"\bph\.? ?d\b",
        r"\bdoctorate\b",
        r"\bdoctoral\b",
        r"\bjuris doctor\b",
        r"\bdoctor of (?:philosophy|medicine|pharmacy|nursing practice|education|science|business administration|osteopathic medicine|dental surgery|veterinary medicine)\b",
    ),
}

# Case-sensitive acronyms. Bare MA/MS are US state abbreviations and "MS Office",
# so they only count next to "degree" or another degree.
_ACRONYMS = {
    "high_school": (r"(?<![A-Za-z])GED(?![A-Za-z])",),
    "associate": (r"(?<![A-Za-z.])(?:A\.A\.S?|A\.S\.|AAS)(?![A-Za-z])",),
    "bachelors": (
        r"(?<![A-Za-z.])(?:B\.?S\.?|B\.?A\.?|BSc|BBA|BEng|BSN)(?![A-Za-z])",
    ),
    "masters": (
        r"(?<![A-Za-z.])(?:M\.S\.|M\.A\.|MSc|MBA|MEng|MFA|MPH|MSW)(?![A-Za-z])",
        r"(?<![A-Za-z.])(?:MS|MA)(?=\s+degree\b|\s*(?:/|or)\s*(?:Ph\.?D|MS|MA|MBA)\b)",
        r"(?<=B[SA]/)M[SA](?![A-Za-z])",
    ),
    "doctorate": (r"(?<![A-Za-z])(?:PharmD|EdD|DNP)(?![A-Za-z])",),
}

_PHRASE_PATTERNS = {
    level: re.compile("|".join(patterns), re.IGNORECASE) for level, patterns in _PHRASES.items()
}
_ACRONYM_PATTERNS = {
    level: re.compile("|".join(patterns)) for level, patterns in _ACRONYMS.items()
}


def find_degree_mentions(description):
    """Return the degree levels a job description mentions."""
    text = description or ""
    if "&" in text:
        text = html.unescape(text)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    return [
        level for level in DEGREE_LEVELS
        if _PHRASE_PATTERNS[level].search(text) or _ACRONYM_PATTERNS[level].search(text)
    ]


def degree_credit(education):
    """Split a candidate's degrees into listed ones and ones held only by implication.

    Listed: the highest degree plus a master's (under a PhD) or associate's they confirmed.
    Implied: lower degrees a higher one covers, except a master's under a PhD and an
    associate's under a bachelor's or higher, which must be confirmed.
    """
    education = education or {}
    highest = education.get("highest_degree")
    if highest not in DEGREE_LEVELS:
        return [], []
    rank = DEGREE_LEVELS.index(highest)
    listed = {highest}
    if highest == "doctorate" and education.get("has_masters"):
        listed.add("masters")
    if rank >= 2 and education.get("has_associate"):
        listed.add("associate")
    implied = set()
    if rank >= 1:
        implied.add("high_school")
    if rank >= 3:
        implied.add("bachelors")
    implied -= listed
    order = lambda levels: [level for level in DEGREE_LEVELS if level in levels]
    return order(listed), order(implied)


def qualification_score(listed, implied, mentioned):
    """Share of the listed degrees the posting mentions; half credit if it only mentions an implied one."""
    if not listed:
        return 0.0
    share = sum(level in mentioned for level in listed) / len(listed)
    if share:
        return share
    return 0.5 if any(level in mentioned for level in implied) else 0.0


def ensure_schema(connection):
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


def parse_postings(connection, rebuild=False, batch_size=5000):
    """Parse postings without metadata (or all, when rebuilding). Returns the count parsed."""
    columns = ", ".join(DEGREE_COLUMNS.values())
    placeholders = ", ".join("?" for _ in range(len(DEGREE_LEVELS) + 1))
    missing = "" if rebuild else (
        "AND NOT EXISTS (SELECT 1 FROM job_posting_metadata m WHERE m.job_posting_id = j.job_posting_id)"
    )
    last_id = 0
    total = 0
    while True:
        rows = connection.execute(
            f"""SELECT j.job_posting_id, j.job_description FROM job_postings j
                WHERE j.job_posting_id > ? {missing} ORDER BY j.job_posting_id LIMIT ?""",
            (last_id, batch_size),
        ).fetchall()
        if not rows:
            return total
        records = []
        for job_id, description in rows:
            mentioned = find_degree_mentions(description)
            records.append((job_id, *(int(level in mentioned) for level in DEGREE_LEVELS)))
        connection.executemany(
            f"INSERT OR REPLACE INTO job_posting_metadata (job_posting_id, {columns}) VALUES ({placeholders})",
            records,
        )
        connection.commit()
        last_id = rows[-1][0]
        total += len(rows)
        print(f"Parsed degrees for {total:,} postings.", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Flag the degrees mentioned in job descriptions.")
    parser.add_argument("--rebuild", action="store_true", help="Re-parse every posting.")
    args = parser.parse_args()
    connection = sqlite3.connect(DATABASE_PATH, timeout=120)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=120000")
        ensure_schema(connection)
        total = parse_postings(connection, rebuild=args.rebuild)
    finally:
        connection.close()
    print(f"Degree parsing finished: {total:,} postings parsed.", flush=True)


if __name__ == "__main__":
    sys.exit(main())
