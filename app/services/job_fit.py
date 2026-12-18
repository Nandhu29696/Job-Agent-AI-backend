"""
Deterministic job fit: how a shared resume snapshot meets one job's criteria.

Explainable by construction (REQ-010): every requirement is listed as matched
or missing, with the resume sections that evidence it. Only work-related parts
of the snapshot are inputs — never the personal block (name, contact details,
location, photo, date of birth, nationality, gender, marital or visa status),
so protected or irrelevant characteristics cannot influence the result (REQ-020).
"""
from __future__ import annotations

import re
from datetime import date

# The only snapshot sections job fit reads, in the order evidence is reported
EVIDENCE_SECTIONS = ("skills", "experience", "projects", "certifications", "education", "summary")
SECTION_LABELS = {
    "skills": "Skills", "experience": "Experience", "projects": "Projects",
    "certifications": "Certifications and licenses", "education": "Education", "summary": "Summary",
}

# Weights of each criterion; criteria the job doesn't define are left out and the rest rescaled
WEIGHTS = {"required_skills": 60, "preferred_skills": 20, "experience": 20}

# Common spellings of the same technology; matching any one counts as the skill
ALIAS_GROUPS = [
    {"javascript", "js", "ecmascript"},
    {"typescript", "ts"},
    {"postgresql", "postgres", "psql"},
    {"kubernetes", "k8s"},
    {"golang", "go"},
    {"node.js", "nodejs", "node"},
    {"react", "react.js", "reactjs"},
    {"vue", "vue.js", "vuejs"},
    {"next.js", "nextjs"},
    {"c#", "csharp"},
    {"c++", "cpp"},
    {".net", "dotnet"},
    {"amazon web services", "aws"},
    {"google cloud", "gcp", "google cloud platform"},
    {"microsoft azure", "azure"},
    {"machine learning", "ml"},
    {"continuous integration", "ci/cd", "ci"},
    {"rest", "restful", "rest api", "rest apis"},
]
_ALIASES = {name: group for group in ALIAS_GROUPS for name in group}

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
PRESENT_WORDS = ("present", "current", "now", "today", "ongoing", "till date", "to date", "date")
YEAR_RE = re.compile(r"\b(19[5-9]\d|20\d\d)\b")
MONTH_NAME_RE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?(?![a-z])")
MONTH_BEFORE_YEAR_RE = re.compile(r"\b(\d{1,2})\s*[/.-]\s*(?:19|20)\d\d\b")
MONTH_AFTER_YEAR_RE = re.compile(r"\b(?:19|20)\d\d\s*[/.-]\s*(\d{1,2})\b")


# ── Text helpers ─────────────────────────────────────────────────────────────

def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def variants(skill: str) -> set[str]:
    s = normalize(skill)
    return set(_ALIASES.get(s, {s}))


def _mentions(text: str, term: str) -> bool:
    # whole-term match; '+', '#' and '.' count as part of a term so "c" doesn't match "c++"
    return re.search(rf"(?<![a-z0-9+#]){re.escape(term)}(?![a-z0-9+#])", text) is not None


def _join(*parts) -> str:
    out = []
    for p in parts:
        if isinstance(p, str):
            out.append(p)
        elif isinstance(p, (list, tuple)):
            out.extend(x for x in p if isinstance(x, str))
    return normalize(" \n ".join(out))


def evidence_text(snapshot: dict) -> dict[str, object]:
    """The work-related text job fit may use, per section. Personal data is never read."""
    snap = snapshot or {}
    skill_items = [normalize(i) for g in snap.get("skills") or [] for i in (g.get("items") or []) if isinstance(i, str)]
    return {
        "skill_items": set(skill_items),
        "skills": _join(skill_items),
        "experience": _join(*[[e.get("title", ""), *(e.get("bullets") or [])] for e in snap.get("experience") or []]),
        "projects": _join(*[[p.get("name", ""), p.get("role", ""), p.get("description", ""), *(p.get("bullets") or [])]
                            for p in snap.get("projects") or []]),
        "certifications": _join(*[[c.get("name", ""), c.get("detail", "")]
                                  for c in [*(snap.get("certifications") or []), *(snap.get("licenses") or [])]]),
        "education": _join(*[[e.get("degree", ""), e.get("details", "")] for e in snap.get("education") or []]),
        "summary": _join(snap.get("summary", "")),
    }


def skill_evidence(evidence: dict, skill: str) -> list[str]:
    """Sections of the snapshot that show the skill, in EVIDENCE_SECTIONS order."""
    names = variants(skill)
    found = []
    if names & evidence["skill_items"] or any(_mentions(evidence["skills"], n) for n in names):
        found.append("skills")
    # One- and two-letter skills ("R", "Go", "C") are too ambiguous to find in prose
    prose_names = [n for n in names if len(n) > 2]
    for section in EVIDENCE_SECTIONS[1:]:
        if any(_mentions(evidence[section], n) for n in prose_names):
            found.append(section)
    return found


# ── Experience ───────────────────────────────────────────────────────────────

def parse_month(value: str, today: date) -> date | None:
    """Best-effort parse of a free-text resume date such as 'Mar 2021', '03/2021',
    '2021-03', '2021' or 'Present'. A bare year is read as mid-year. Unreadable → None."""
    s = normalize(value)
    if not s:
        return None
    if any(w in s for w in PRESENT_WORDS) and not YEAR_RE.search(s):
        return today.replace(day=1)
    year = YEAR_RE.search(s)
    if not year:
        return None
    month = None
    if m := MONTH_NAME_RE.search(s):
        month = MONTHS[m.group(1)]
    elif (m := MONTH_BEFORE_YEAR_RE.search(s)) or (m := MONTH_AFTER_YEAR_RE.search(s)):
        month = int(m.group(1)) if 1 <= int(m.group(1)) <= 12 else None
    return date(int(year.group(1)), month or 7, 1)


def experience_years(snapshot: dict, today: date | None = None) -> dict:
    """Total years across dated roles, counting overlapping roles once."""
    today = today or date.today()
    intervals, undated = [], 0
    for role in (snapshot or {}).get("experience") or []:
        start = parse_month(role.get("start", ""), today)
        end = today.replace(day=1) if role.get("current") else parse_month(role.get("end", ""), today)
        if start is None or end is None or end < start:
            undated += 1
            continue
        intervals.append((min(start, today), min(end, today)))
    months = 0
    cursor = None
    for start, end in sorted(intervals):
        if cursor is not None and start <= cursor:
            start = cursor
        if end > start:
            months += (end.year - start.year) * 12 + (end.month - start.month)
        cursor = max(cursor or end, end)
    return {"years": round(months / 12, 1) if intervals else None,
            "dated_roles": len(intervals), "undated_roles": undated}


# ── Job fit ──────────────────────────────────────────────────────────────────

def _skill_rows(skills: list[str], evidence: dict) -> list[dict]:
    rows = []
    for skill in skills or []:
        found = skill_evidence(evidence, skill)
        rows.append({"skill": skill, "matched": bool(found), "evidence": found})
    return rows


def assess(job_criteria: dict, snapshot: dict, today: date | None = None) -> dict:
    """job_criteria: required_skills, preferred_skills, min_experience_years."""
    evidence = evidence_text(snapshot)
    required = _skill_rows(job_criteria.get("required_skills") or [], evidence)
    preferred = _skill_rows(job_criteria.get("preferred_skills") or [], evidence)
    min_years = job_criteria.get("min_experience_years")
    exp = experience_years(snapshot, today)
    meets = None
    if min_years:
        meets = exp["years"] is not None and exp["years"] >= min_years
    experience = {"required_years": min_years, "candidate_years": exp["years"], "meets": meets,
                  "dated_roles": exp["dated_roles"], "undated_roles": exp["undated_roles"]}

    fractions = {}
    if required:
        fractions["required_skills"] = sum(r["matched"] for r in required) / len(required)
    if preferred:
        fractions["preferred_skills"] = sum(r["matched"] for r in preferred) / len(preferred)
    if min_years:
        fractions["experience"] = min(1.0, (exp["years"] or 0) / min_years)
    weights = {k: WEIGHTS[k] for k in fractions}
    total = sum(weights.values())
    score = round(100 * sum(weights[k] * f for k, f in fractions.items()) / total) if total else None

    return {
        "score": score,
        "required_skills": required,
        "preferred_skills": preferred,
        "experience": experience,
        "weights": weights,
        "inputs": [SECTION_LABELS[s] for s in EVIDENCE_SECTIONS],
    }


def has_skill(snapshot: dict, skill: str) -> bool:
    return bool(skill_evidence(evidence_text(snapshot), skill))
