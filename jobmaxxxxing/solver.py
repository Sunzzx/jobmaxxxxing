"""Screening question, MCQ, and coding assessment solver (Ollama + deterministic rules)."""

from __future__ import annotations

import json
import urllib.request
from typing import List, Optional

from jobmaxxxxing.profile import CandidateProfile


def _query_ollama(prompt: str, timeout: int = 12) -> Optional[str]:
    """Use local Ollama if running and a model is available."""
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags")
        with urllib.request.urlopen(req, timeout=2) as resp:
            tags = json.loads(resp.read().decode("utf-8"))
        models = [m.get("name") for m in tags.get("models", []) if m.get("name")]
        if not models:
            return None
        gen_req = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate",
            data=json.dumps({"model": models[0], "prompt": prompt, "stream": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(gen_req, timeout=timeout) as resp:
            out = json.loads(resp.read().decode("utf-8")).get("response", "").strip()
            return out or None
    except Exception:
        return None


def answer_text_question(question: str, profile: CandidateProfile, company: str = "", role: str = "") -> str:
    """Answer an open-ended or structured ATS form question."""
    q = question.lower().strip()

    if any(k in q for k in ("first name", "given name")):
        return profile.first_name
    if any(k in q for k in ("last name", "family name", "surname")):
        return profile.last_name
    if "full name" in q or q == "name":
        return profile.full_name
    if "email" in q:
        return profile.email
    if "phone" in q or "mobile" in q:
        return profile.phone
    if "github" in q:
        return profile.github
    if "linkedin" in q:
        return profile.linkedin or profile.github
    if "portfolio" in q or "website" in q or "personal site" in q:
        return profile.portfolio or profile.github
    if "university" in q or "school" in q or "college" in q:
        return profile.university
    if "degree" in q:
        return profile.degree
    if "graduation" in q or "grad year" in q:
        return profile.graduation_year
    if "city" in q or "location" in q or "where are you based" in q:
        return profile.location
    if "country" in q:
        return profile.country
    if "years of experience" in q or "how many years" in q:
        return profile.years_experience
    if "notice period" in q or "when can you start" in q or "start date" in q:
        return profile.notice_period
    if "salary" in q or "compensation" in q or "ctc" in q:
        return profile.salary_expectation
    if "referred" in q or "how did you hear" in q:
        return "Company Careers Page"

    # Try local Ollama for custom / open-ended prompts
    llm_answer = _query_ollama(
        f"You are {profile.full_name}, a CS/Data Science student at {profile.university} "
        f"(GitHub: {profile.github}) applying for {role} at {company}. "
        f"Answer this job application question concisely in 2-3 sentences:\n{question}"
    )
    if llm_answer:
        return llm_answer

    if "why" in q or "interest" in q or "cover letter" in q or "about yourself" in q:
        return (
            f"I am a Data Science and Computer Science student at {profile.university} "
            f"with strong experience in Python, machine learning systems, and production software engineering "
            f"(projects at {profile.github}). I am excited to contribute to {company} as a {role}."
        )
    return (
        f"Experienced in Python, ML engineering, and distributed systems at {profile.university}; "
        f"portfolio available at {profile.github}."
    )


def choose_option(question: str, options: List[str], profile: CandidateProfile) -> int:
    """Choose the best index for a select dropdown or radio-button MCQ / screening question."""
    if not options:
        return 0
    q = question.lower()

    # Demographic / EEO questions -> Decline to self-identify
    if any(k in q for k in ("gender", "race", "ethnicity", "veteran", "disability", "hispanic", "pronoun")):
        for i, opt in enumerate(options):
            ol = opt.lower()
            if any(k in ol for k in ("decline", "prefer not", "don't wish", "do not wish")):
                return i

    # Visa / Sponsorship
    if "sponsor" in q or "visa" in q:
        target = "yes" if profile.requires_sponsorship_us else "no"
        for i, opt in enumerate(options):
            if target in opt.lower():
                return i

    # Work authorization / Legal age / Terms
    if any(k in q for k in ("authorized", "eligible", "legally", "18 years", "agree", "consent", "privacy", "acknowledge")):
        for i, opt in enumerate(options):
            if opt.strip().lower().startswith("yes") or "i agree" in opt.lower() or "acknowledge" in opt.lower():
                return i

    # Technical MCQ heuristic
    best_idx = 0
    best_score = -1
    for i, opt in enumerate(options):
        ol = opt.lower()
        score = 0
        if any(k in ol for k in ("o(n)", "o(1)", "o(log n)", "hash", "distributed", "idempotent", "async")):
            score += 2
        if ol.startswith("yes"):
            score += 1
        if score > best_score:
            best_score = score
            best_idx = i
    return best_idx
