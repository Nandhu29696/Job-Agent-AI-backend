"""
What a candidate shares with an employer.

A snapshot is a frozen copy of one resume, minus what an employer must not
receive (REQ-020 and data minimization):
- protected or irrelevant personal characteristics (photo, date of birth,
  nationality, marital status, gender);
- third-party personal data (references) and boilerplate (declaration);
- any section the candidate has hidden on that resume.

The candidate sees exactly this snapshot before confirming, and HR sees only
this snapshot, never the live resume.
"""
from app.models.resume import Resume
from app.schemas.resume import ResumeData
from app.services.ats import resume_to_text

EXCLUDED_PERSONAL = {
    "photo": "Photo",
    "date_of_birth": "Date of birth",
    "nationality": "Nationality",
    "marital_status": "Marital status",
    "gender": "Gender",
}
EXCLUDED_SECTIONS = {"references": "References", "declaration": "Declaration"}
LAYOUT_KEYS = {"section_order", "hidden_sections"}

MIN_SHAREABLE_TEXT = 80  # characters of resume text; below this there is nothing useful to review


def build_snapshot(resume: Resume) -> dict:
    data = ResumeData.model_validate(resume.data or {}).model_dump()
    hidden = set(data.get("hidden_sections") or [])
    personal = {k: v for k, v in data["personal"].items() if k not in EXCLUDED_PERSONAL}
    sections = {
        k: v for k, v in data.items()
        if k != "personal" and k not in EXCLUDED_SECTIONS and k not in LAYOUT_KEYS and k not in hidden
    }
    return {"resume_title": resume.title, "country": resume.country, "personal": personal, **sections}


def excluded_labels(resume: Resume) -> list[str]:
    """Human-readable list of what the resume contains but will not be shared."""
    data = ResumeData.model_validate(resume.data or {}).model_dump()
    out = [label for key, label in EXCLUDED_PERSONAL.items() if data["personal"].get(key)]
    out += [label for key, label in EXCLUDED_SECTIONS.items() if data.get(key)]
    hidden = set(data.get("hidden_sections") or [])
    out += [f"Hidden section: {key.replace('_', ' ')}" for key in sorted(hidden) if data.get(key)]
    return out


def is_shareable(snapshot: dict) -> bool:
    return len(resume_to_text(snapshot)) >= MIN_SHAREABLE_TEXT


def summarize(snapshot: dict) -> dict:
    """Compact fields for candidate lists."""
    personal = snapshot.get("personal") or {}
    latest = (snapshot.get("experience") or [{}])[0]
    role = " at ".join(x for x in (latest.get("title"), latest.get("company")) if x)
    skills = [s for group in snapshot.get("skills") or [] for s in group.get("items") or []]
    return {
        "full_name": personal.get("full_name") or "",
        "headline": personal.get("headline") or "",
        "email": personal.get("email") or "",
        "location": personal.get("location") or "",
        "latest_role": role,
        "skills": skills[:15],
    }
