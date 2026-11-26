"""
career_answer_guide.py — REX-489 guided Answer Bank.

Auto-apply (career_apply_queue, REX-479) can only fill in what the owner has told
Rex. Before this, the Answer Bank was a blank list with an "add answer"
button, so it was never filled in and every application would have stopped
at the first "Are you authorized to work in the U.S.?" question.

This module is the questionnaire: the questions job applications keep
asking, each with the format its answer must take (yes/no, multiple choice,
dropdown, short or long text, link, month, number). The iOS app renders one
question at a time with the right control; this module validates the answer
and saves it where auto-apply already reads from:

  * most answers -> career_answers (question text = the canonical wording,
    source "guide", guide_key = the question's key), which
    career_apply_queue.applicant_brief() lists for the browser agent;
  * link questions (GitHub, portfolio) -> career_profile, which the brief
    already lists as applicant details.

Readiness: auto-apply is "ready" once every required question has an answer.
career_apply_queue.update_settings() refuses to switch the daily batch on
before that.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Optional

from database import get_connection

DECLINE = "I don't wish to answer"

# Each question: key, prompt (the canonical wording the agent matches against),
# type, options (choice/dropdown/yesno), required, help, placeholder,
# profile_field (stored on career_profile instead of the answer bank),
# category (Answer Bank grouping).
SECTIONS: List[Dict[str, Any]] = [
    {
        "key": "eligibility",
        "title": "Work eligibility",
        "subtitle": "Almost every application asks these first.",
        "systemImage": "checkmark.shield.fill",
        "questions": [
            {"key": "work_authorized", "type": "yesno", "required": True,
             "prompt": "Are you legally authorized to work in the United States?",
             "help": "Answer for the country of the jobs Rex applies to (the U.S.)."},
            {"key": "sponsorship", "type": "yesno", "required": True,
             "prompt": "Will you now or in the future require sponsorship for employment visa status (e.g. H-1B)?",
             "help": "Employers use this to filter applicants, so it has to be accurate."},
            {"key": "over_18", "type": "yesno", "required": True,
             "prompt": "Are you at least 18 years old?"},
            {"key": "citizenship", "type": "dropdown", "required": False,
             "prompt": "What is your citizenship or work authorization status?",
             "options": ["U.S. citizen", "U.S. permanent resident (green card)", "F-1 student visa (OPT/CPT)",
                         "Other work visa", DECLINE],
             "help": "Some roles (government, defense) ask for this. Optional."},
        ],
    },
    {
        "key": "availability",
        "title": "Availability",
        "subtitle": "When and where you can work.",
        "systemImage": "calendar",
        "questions": [
            {"key": "start_date", "type": "month", "required": True,
             "prompt": "When is the earliest you can start a full-time role?",
             "help": "Usually the month after you graduate."},
            {"key": "role_type", "type": "choice", "required": True,
             "prompt": "What kind of positions are you looking for?",
             "options": ["Full-time roles only", "Internships only", "Both full-time roles and internships"]},
            {"key": "relocation", "type": "choice", "required": True,
             "prompt": "Are you willing to relocate for this position?",
             "options": ["Yes, anywhere in the U.S.", "Yes, within the Southeast", "No, I'm staying in my local area"]},
            {"key": "travel", "type": "dropdown", "required": False,
             "prompt": "How much travel are you willing to do for work?",
             "options": ["None", "Up to 10%", "Up to 25%", "Up to 50%", "More than 50%"]},
        ],
    },
    {
        "key": "background",
        "title": "Background",
        "subtitle": "Experience and how you found the job.",
        "systemImage": "graduationcap.fill",
        "questions": [
            {"key": "years_experience", "type": "dropdown", "required": True,
             "prompt": "How many years of professional software engineering experience do you have?",
             "options": ["None yet (student)", "Less than 1 year", "1-2 years", "3 or more years"]},
            {"key": "degree_in_progress", "type": "yesno", "required": True,
             "prompt": "Do you have, or are you completing, a bachelor's degree in Computer Science, Software Engineering or a related field?"},
            {"key": "gpa", "type": "number", "required": False, "min": 0, "max": 4,
             "prompt": "What is your cumulative GPA (on a 4.0 scale)?",
             "placeholder": "3.5", "help": "Optional. Leave it blank and Rex won't share it."},
            {"key": "salary", "type": "text", "required": True,
             "prompt": "What are your salary expectations?",
             "placeholder": "$60,000 - $75,000, open to discussion",
             "help": "A range with \"open to discussion\" works well for new-grad roles."},
            {"key": "how_heard", "type": "dropdown", "required": True,
             "prompt": "How did you hear about this position?",
             "options": ["Online job board", "Company website", "LinkedIn", "University career center", "Referral"]},
        ],
    },
    {
        "key": "links",
        "title": "Links",
        "subtitle": "Developer roles almost always ask for these.",
        "systemImage": "link",
        "questions": [
            {"key": "github_url", "type": "url", "required": True, "profile_field": "github_url",
             "prompt": "GitHub profile URL", "placeholder": "https://github.com/your-name",
             "help": "Recruiters look at this for developer roles."},
            {"key": "portfolio_url", "type": "url", "required": False, "profile_field": "portfolio_url",
             "prompt": "Portfolio or personal website URL", "placeholder": "https://your-site.dev",
             "help": "Optional."},
        ],
    },
    {
        "key": "in_your_words",
        "title": "In your own words",
        "subtitle": "Rex adapts these for each company; it never sends them word for word.",
        "systemImage": "text.quote",
        "questions": [
            {"key": "why_role", "type": "longtext", "required": True, "max_len": 1200,
             "prompt": "Why are you interested in an entry-level software engineering role?",
             "placeholder": "What draws you to software, what you want to learn, the kind of team you want...",
             "help": "Two to four sentences. Applications ask \"Why this role?\" a lot."},
            {"key": "proud_project", "type": "longtext", "required": False, "max_len": 1500,
             "prompt": "Describe a project you're proud of.",
             "placeholder": "Rex: a personal AI assistant I built and run 24/7...",
             "help": "Optional, but it makes cover letters and long answers much stronger."},
        ],
    },
    {
        "key": "self_id",
        "title": "Voluntary self-identification",
        "subtitle": "Optional. Employers can't use these in hiring decisions. If you skip them, Rex declines.",
        "systemImage": "person.crop.circle",
        "questions": [
            {"key": "gender", "type": "dropdown", "required": False,
             "prompt": "Gender", "options": ["Male", "Female", "Non-binary", DECLINE]},
            {"key": "hispanic_latino", "type": "dropdown", "required": False,
             "prompt": "Are you Hispanic or Latino?", "options": ["Yes", "No", DECLINE]},
            {"key": "race", "type": "dropdown", "required": False,
             "prompt": "Race / ethnicity",
             "options": ["American Indian or Alaska Native", "Asian", "Black or African American",
                         "Native Hawaiian or Other Pacific Islander", "White", "Two or more races", DECLINE]},
            {"key": "veteran", "type": "dropdown", "required": False,
             "prompt": "Veteran status",
             "options": ["I am not a protected veteran", "I identify as one or more of the classifications of protected veteran", DECLINE]},
            {"key": "disability", "type": "dropdown", "required": False,
             "prompt": "Disability status",
             "options": ["No, I don't have a disability", "Yes, I have a disability (or previously had one)", DECLINE]},
        ],
    },
]

TYPES = {"yesno", "choice", "dropdown", "text", "longtext", "url", "month", "number"}
_BY_KEY = {q["key"]: (s, q) for s in SECTIONS for q in s["questions"]}
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"]
_URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)


class GuideError(ValueError):
    """An answer that doesn't fit its question's format."""


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def init_guide(conn=None) -> None:
    """career_answers gains guide_key so a guide answer is one row that gets
    updated in place, never duplicated."""
    own = conn is None
    conn = conn or get_connection()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(career_answers)").fetchall()}
        if cols and "guide_key" not in cols:
            conn.execute("ALTER TABLE career_answers ADD COLUMN guide_key TEXT")
        if cols:
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_career_answers_guide_key "
                         "ON career_answers(guide_key) WHERE guide_key IS NOT NULL")
        conn.commit()
    finally:
        if own:
            conn.close()


def _stored_answers() -> Dict[str, str]:
    init_guide()
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT guide_key, answer FROM career_answers WHERE guide_key IS NOT NULL"
        ).fetchall()
        return {r["guide_key"]: r["answer"] or "" for r in rows}
    finally:
        conn.close()


def _profile() -> dict:
    from services import career_service
    return career_service.get_profile().get("profile") or {}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def normalize(question: dict, raw: Any) -> str:
    """Return the answer as it should be stored, or raise GuideError."""
    qtype = question["type"]
    text = ("" if raw is None else str(raw)).strip()
    if not text:
        raise GuideError("Answer can't be empty. Use \"clear\" to remove an answer.")
    if qtype == "yesno":
        low = text.lower()
        if low in ("yes", "y", "true"):
            return "Yes"
        if low in ("no", "n", "false"):
            return "No"
        raise GuideError("Answer Yes or No.")
    if qtype in ("choice", "dropdown"):
        for opt in question["options"]:
            if text.lower() == opt.lower():
                return opt
        raise GuideError("Pick one of the listed options.")
    if qtype == "url":
        if not _URL_RE.match(text):
            raise GuideError("Enter a full link starting with https://")
        return text
    if qtype == "month":
        # "June 2027" or "2027-06"
        m = re.match(r"^(\d{4})-(\d{1,2})$", text)
        if m:
            year, month = int(m.group(1)), int(m.group(2))
        else:
            parts = text.split()
            if len(parts) != 2 or parts[0].capitalize() not in _MONTHS or not parts[1].isdigit():
                raise GuideError("Use a month and year, like June 2027.")
            month, year = _MONTHS.index(parts[0].capitalize()) + 1, int(parts[1])
        if not 1 <= month <= 12:
            raise GuideError("Use a month and year, like June 2027.")
        today = date.today()
        if (year, month) < (today.year, today.month) or year > today.year + 5:
            raise GuideError("Pick a month between now and five years from now.")
        return f"{_MONTHS[month - 1]} {year}"
    if qtype == "number":
        try:
            value = float(text)
        except ValueError:
            raise GuideError("Enter a number.")
        lo, hi = question.get("min"), question.get("max")
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            raise GuideError(f"Enter a number from {lo} to {hi}.")
        return f"{value:.2f}".rstrip("0").rstrip(".")
    # text / longtext
    limit = question.get("max_len", 200 if qtype == "text" else 1500)
    if len(text) > limit:
        raise GuideError(f"Keep it under {limit} characters.")
    if qtype == "longtext" and len(text) < 20:
        raise GuideError("Write at least a sentence or two.")
    return text


# ---------------------------------------------------------------------------
# Read / write
# ---------------------------------------------------------------------------

def _current_answer(q: dict, stored: Dict[str, str], profile: dict) -> str:
    if q.get("profile_field"):
        return (profile.get(q["profile_field"]) or "").strip()
    return (stored.get(q["key"]) or "").strip()


def get_guide() -> dict:
    stored, profile = _stored_answers(), _profile()
    sections, answered, total, req_done, req_total = [], 0, 0, 0, 0
    for s in SECTIONS:
        qs = []
        for q in s["questions"]:
            ans = _current_answer(q, stored, profile)
            item = {k: q[k] for k in ("key", "prompt", "type", "required") }
            for opt in ("options", "help", "placeholder", "min", "max", "max_len"):
                if opt in q:
                    item[opt] = q[opt]
            item["answer"] = ans or None
            qs.append(item)
            total += 1
            answered += bool(ans)
            if q["required"]:
                req_total += 1
                req_done += bool(ans)
        sections.append({"key": s["key"], "title": s["title"], "subtitle": s["subtitle"],
                         "systemImage": s["systemImage"], "questions": qs})
    missing = [q["prompt"] for s in SECTIONS for q in s["questions"]
               if q["required"] and not _current_answer(q, stored, profile)]
    return {
        "sections": sections,
        "progress": {"answered": answered, "total": total,
                     "required_answered": req_done, "required_total": req_total},
        "ready": req_done == req_total,
        "missing_required": missing,
    }


def is_ready() -> bool:
    return get_guide()["ready"]


def save_answer(key: str, raw: Any) -> dict:
    if key not in _BY_KEY:
        raise GuideError("Unknown question.")
    section, q = _BY_KEY[key]
    value = normalize(q, raw)
    if q.get("profile_field"):
        from services import career_service
        career_service.update_profile({q["profile_field"]: value})
    else:
        init_guide()
        conn = get_connection()
        try:
            conn.execute(
                """
                INSERT INTO career_answers (question, answer, category, verified, source, guide_key)
                VALUES (?, ?, ?, 1, 'guide', ?)
                ON CONFLICT(guide_key) WHERE guide_key IS NOT NULL DO UPDATE SET
                    question = excluded.question, answer = excluded.answer, category = excluded.category,
                    verified = 1, updated_at = CURRENT_TIMESTAMP
                """,
                (q["prompt"], value, section["key"], key),
            )
            conn.commit()
        finally:
            conn.close()
    return get_guide()


def clear_answer(key: str) -> dict:
    if key not in _BY_KEY:
        raise GuideError("Unknown question.")
    _, q = _BY_KEY[key]
    if q.get("profile_field"):
        from services import career_service
        career_service.update_profile({q["profile_field"]: ""})
    else:
        init_guide()
        conn = get_connection()
        try:
            conn.execute("DELETE FROM career_answers WHERE guide_key = ?", (key,))
            conn.commit()
        finally:
            conn.close()
    return get_guide()
