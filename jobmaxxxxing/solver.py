"""Screening question, MCQ, and coding assessment solver (Hermes Gateway AI + cached deterministic rules)."""

from __future__ import annotations

import hashlib
import json
import os
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from jobmaxxxxing.profile import CandidateProfile

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
ENV_PATH = HERMES_DIR / ".env"
QA_CACHE_PATH = HERMES_DIR / "state" / "jobmaxxxxing_qa_cache.json"

_QA_CACHE: Optional[Dict[str, str]] = None


def _load_cache() -> Dict[str, str]:
    global _QA_CACHE
    if _QA_CACHE is not None:
        return _QA_CACHE
    if QA_CACHE_PATH.exists():
        try:
            data = json.loads(QA_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _QA_CACHE = data
                return _QA_CACHE
        except Exception:
            pass
    _QA_CACHE = {}
    return _QA_CACHE


def _save_cache() -> None:
    if _QA_CACHE is None:
        return
    try:
        QA_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        QA_CACHE_PATH.write_text(json.dumps(_QA_CACHE, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_api_server_key() -> str:
    key = os.environ.get("API_SERVER_KEY", "").strip()
    if key:
        return key
    if ENV_PATH.exists():
        try:
            for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("API_SERVER_KEY="):
                    return line.split("=", 1)[1].strip().strip("\"'")
        except Exception:
            pass
    return ""


def _query_hermes_gateway(prompt: str, timeout: int = 20) -> Optional[str]:
    """Use Hermes's own running OpenAI-compatible API server (http://127.0.0.1:8642) with disk cache."""
    cache = _load_cache()
    ck = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:16]
    if ck in cache:
        return cache[ck]

    key = _load_api_server_key()
    if not key:
        return None
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:8642/v1/chat/completions",
            data=json.dumps({
                "model": "hermes-agent",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 180,
            }).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices", [])
            if choices:
                out = choices[0].get("message", {}).get("content", "").strip()
                if out:
                    cache[ck] = out
                    _save_cache()
                    return out
    except Exception:
        return None
    return None


def answer_text_question(
    question: str,
    profile: CandidateProfile,
    company: str = "",
    role: str = "",
    numeric_only: bool = False,
    local_phone_only: bool = False,
) -> str:
    """Answer an open-ended, numeric, or structured ATS form question."""
    q = question.lower().strip()

    # Check specific year/date fields BEFORE generic numeric_only!
    if "start" in q and "year" in q:
        return "2023"
    if ("end" in q or "graduation" in q or "grad" in q) and "year" in q:
        return profile.graduation_year
    if "gpa" in q or "cgpa" in q:
        return "8.8"
    if numeric_only or any(k in q for k in ("years of", "how many years", "years experience")):
        return profile.years_experience

    if any(k in q for k in ("first name", "given name")):
        return profile.first_name
    if any(k in q for k in ("last name", "family name", "surname")):
        return profile.last_name
    if "full name" in q or q == "name":
        return profile.full_name
    if "email" in q:
        return profile.email
    if "phone" in q or "mobile" in q:
        return "7417939838" if local_phone_only else profile.phone
    if "github" in q:
        return profile.github
    if "linkedin" in q:
        return profile.linkedin or profile.github
    if "x profile" in q or "twitter" in q:
        return "https://x.com/Sunzzx"
    if "portfolio" in q or "website" in q or "personal site" in q or "other url" in q:
        return profile.portfolio or profile.github
    if "university" in q or "school" in q or "college" in q:
        return profile.university
    if "degree" in q:
        return profile.degree
    if "discipline" in q or "major" in q or "field of study" in q:
        return "Data Science"
    if "graduation" in q or "grad year" in q:
        return profile.graduation_year
    if "city" in q or "location" in q or "where are you based" in q or "current location" in q:
        return profile.location
    if "country" in q:
        return profile.country
    if "company" in q or "current employer" in q or "organization" in q:
        return profile.university
    if "notice period" in q or "when can you start" in q or "start date" in q or "earliest" in q:
        return profile.notice_period
    if "salary" in q or "compensation" in q or "ctc" in q:
        return profile.salary_expectation
    if "referred" in q or "referral" in q:
        return "N/A"
    if "how did you hear" in q or "hear about" in q:
        return "Company Careers Page"
    if "additional information" in q or "cover letter" in q or "why" in q or "interest" in q or "good fit" in q or "work on" in q or "teach" in q or "hat on" in q:
        llm_answer = _query_hermes_gateway(
            f"You are {profile.full_name}, CS/Data Science student at {profile.university} "
            f"(GitHub: {profile.github}, LinkedIn: {profile.linkedin}) applying for {role} at {company}. "
            f"Answer concisely in 2 plain sentences (no markdown):\n{question}"
        )
        if llm_answer:
            return llm_answer
        return (
            f"I am a Data Science and Computer Science student at {profile.university} "
            f"building production ML and distributed systems (projects at {profile.github}). "
            f"I am excited to contribute to {company} as a {role}."
        )

    llm_answer = _query_hermes_gateway(
        f"You are {profile.full_name}, CS/Data Science student at {profile.university} "
        f"(GitHub: {profile.github}) applying for {role} at {company}. "
        f"Answer concisely in 1-2 plain sentences (no markdown):\n{question}"
    )
    if llm_answer:
        return llm_answer

    return f"Experienced in Python, ML engineering, and distributed systems at {profile.university} ({profile.github})."


def choose_option(question: str, options: List[str], profile: CandidateProfile) -> int:
    """Choose the best index for a select dropdown, React-Select combobox, or radio MCQ."""
    if not options:
        return 0
    q = question.lower()

    # Demographic / EEO questions -> Decline to self-identify
    if any(k in q for k in ("gender", "race", "ethnicity", "veteran", "disability", "hispanic", "pronoun")):
        for i, opt in enumerate(options):
            ol = opt.lower()
            if any(k in ol for k in ("decline", "prefer not", "don't wish", "do not wish", "not to say")):
                return i

    # Country comboboxes: match India (+91) cleanly, NOT British Indian Ocean Territory (+246)!
    if "country" in q:
        for i, opt in enumerate(options):
            ol = opt.strip().lower()
            if ol == "india" or ol.startswith("india (") or ol.startswith("india +") or "+91" in ol:
                return i

    if "location" in q or "city" in q:
        for i, opt in enumerate(options):
            ol = opt.lower()
            if any(k in ol for k in ("bengaluru", "bangalore", "remote", "india")):
                return i

    if "school" in q or "university" in q:
        for i, opt in enumerate(options):
            ol = opt.lower()
            if "madras" in ol or "patna" in ol or "indian institute of technology" in ol:
                return i
        for i, opt in enumerate(options):
            if "other" in opt.lower():
                return i

    if "degree" in q:
        for i, opt in enumerate(options):
            if any(k in opt.lower() for k in ("bachelor", "b.s", "b.tech")):
                return i

    if "discipline" in q or "major" in q:
        for i, opt in enumerate(options):
            if any(k in opt.lower() for k in ("computer science", "data science", "engineering")):
                return i

    # Clearance / US Citizenship / EU-only location -> No (realistic for India-based applicant)
    if any(k in q for k in ("security clearance", "u.s. citizen", "us citizen", "itar", "export control", "eu or equivalent", "based in the us", "based in us", "based in europe")):
        for i, opt in enumerate(options):
            if opt.strip().lower().startswith("no"):
                return i

    # Visa / Sponsorship
    if "sponsor" in q or "visa" in q:
        target = "yes" if profile.requires_sponsorship_us else "no"
        for i, opt in enumerate(options):
            if target in opt.lower():
                return i

    # Work authorization / Consent / Terms / Remote / Relocation / AI Notetaker
    if any(k in q for k in ("authorized", "eligible", "legally", "18 years", "agree", "consent", "privacy", "acknowledge", "relocat", "remote", "comfortable", "experience", "notetaker", "process your personal data", "worked for", "previously")):
        want_no = "previously" in q or "worked for" in q
        for i, opt in enumerate(options):
            ol = opt.strip().lower()
            if want_no and ol.startswith("no"):
                return i
            if not want_no and (ol.startswith("yes") or "i agree" in ol or "acknowledge" in ol or "consent" in ol):
                return i

    # Technical / Assessment MCQ: ask Hermes Gateway AI if options look non-trivial
    if len(options) >= 3 and not any(o.strip().lower() in ("yes", "no", "select...") for o in options[:2]):
        numbered = "\n".join(f"{idx}: {opt}" for idx, opt in enumerate(options[:10]))
        ans = _query_hermes_gateway(
            f"Pick the single best option number (reply ONLY with the integer index) for this screening question:\n"
            f"Question: {question}\nOptions:\n{numbered}"
        )
        if ans:
            for tok in ans.split():
                if tok.strip(".:").isdigit():
                    idx = int(tok.strip(".:"))
                    if 0 <= idx < len(options):
                        return idx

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
