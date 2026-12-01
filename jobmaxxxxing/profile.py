"""Candidate profile and resume variant selector for jobmaxxxxing."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
RESUMES_DIR = HERMES_DIR / "resumes"
RESUME_INDEX_PATH = RESUMES_DIR / "RESUME_INDEX.json"
BRAIN_PATH = HERMES_DIR / "state" / "USER_BRAIN.json"


@dataclass
class CandidateProfile:
    first_name: str = "Ayush"
    last_name: str = "Kandwal"
    full_name: str = "Ayush Kandwal"
    email: str = "ayushkandwal2007@gmail.com"
    phone: str = "+91 7417939838"
    location: str = "Bengaluru, India"
    city: str = "Bengaluru"
    country: str = "India"
    university: str = "Indian Institute of Technology Madras (IIT Madras)"
    degree: str = "Bachelor of Science in Data Science and Applications"
    graduation_year: str = "2027"
    github: str = "https://github.com/Sunzzx"
    linkedin: str = "https://www.linkedin.com/in/ayushkandwal/"
    portfolio: str = "https://sunzzx.github.io/ayush-kandwal-portfolio/"
    x_profile: str = "https://x.com/its_ayu5"
    hackerone: str = "https://hackerone.com/sunzzx"
    work_authorized_india: bool = True
    requires_sponsorship_us: bool = True
    years_experience: str = "2"
    notice_period: str = "Immediate"
    salary_expectation: str = "Competitive"
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "CandidateProfile":
        profile = cls()
        if BRAIN_PATH.exists():
            try:
                brain = json.loads(BRAIN_PATH.read_text(encoding="utf-8"))
                ident = brain.get("identity", {})
                if isinstance(ident, dict):
                    if ident.get("name"):
                        profile.full_name = str(ident["name"])
                        parts = profile.full_name.split(None, 1)
                        profile.first_name = parts[0]
                        profile.last_name = parts[1] if len(parts) > 1 else ""
                    if ident.get("email"):
                        profile.email = str(ident["email"])
                    if ident.get("phone"):
                        profile.phone = str(ident["phone"])
                    if ident.get("linkedin"):
                        profile.linkedin = str(ident["linkedin"])
                    if ident.get("github"):
                        profile.github = str(ident["github"])
            except Exception:
                pass
        return profile


def select_resume_pdf(role_title: str, description: str = "") -> Optional[Path]:
    """Select the highest-scoring PDF resume from ~/.hermes/resumes/RESUME_INDEX.json."""
    if not RESUMES_DIR.exists():
        return None

    text = f"{role_title} {description}".lower()
    if RESUME_INDEX_PATH.exists():
        try:
            idx = json.loads(RESUME_INDEX_PATH.read_text(encoding="utf-8"))
            variants = idx.get("variants", [])
            best_score = -1
            best_path: Optional[Path] = None
            for v in variants:
                fname = v.get("filename", "")
                cand = RESUMES_DIR / fname
                if not cand.exists():
                    continue
                kws = [k.lower() for k in v.get("target_keywords", [])]
                score = sum(2 for k in kws if k in text)
                if score > best_score:
                    best_score = score
                    best_path = cand
            if best_path is not None:
                return best_path
            default_name = idx.get("default_resume")
            if default_name and (RESUMES_DIR / default_name).exists():
                return RESUMES_DIR / default_name
        except Exception:
            pass

    pdfs = sorted(RESUMES_DIR.glob("*.pdf"))
    return pdfs[0] if pdfs else None
