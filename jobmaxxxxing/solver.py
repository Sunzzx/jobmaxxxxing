"""Screening question, MCQ, and open-ended ATS solver (fast direct LLM APIs + cached deterministic rules)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from jobmaxxxxing.profile import CandidateProfile

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
ENV_PATH = HERMES_DIR / ".env"
QA_CACHE_PATH = HERMES_DIR / "state" / "jobmaxxxxing_qa_cache.json"

_QA_CACHE: Optional[Dict[str, str]] = None
_ENV_CACHE: Optional[Dict[str, str]] = None
_DEAD_PROVIDERS: set[str] = set()

_ERROR_MARKERS = (
    "isn't available on google antigravity",
    "not available on google antigravity",
    "provider said:",
    "antigravity model error",
    "invalid model selection",
    "transient agent failure",
    "credential pool is exhausted",
    "pick a different model",
)


def _is_error_response(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return True
    return any(m in low for m in _ERROR_MARKERS)


def _load_env() -> Dict[str, str]:
    global _ENV_CACHE
    if _ENV_CACHE is not None:
        return _ENV_CACHE
    env: Dict[str, str] = {}
    if ENV_PATH.exists():
        try:
            for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
        except Exception:
            pass
    _ENV_CACHE = env
    return _ENV_CACHE


def _get_env(name: str) -> str:
    return (os.environ.get(name) or _load_env().get(name) or "").strip()


def _load_cache() -> Dict[str, str]:
    global _QA_CACHE
    if _QA_CACHE is not None:
        return _QA_CACHE
    if QA_CACHE_PATH.exists():
        try:
            data = json.loads(QA_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # Auto-purge any previously poisoned LLM error strings
                cleaned = {k: v for k, v in data.items() if isinstance(v, str) and not _is_error_response(v)}
                _QA_CACHE = cleaned
                if len(cleaned) != len(data):
                    _save_cache()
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


def _post_openai_chat(url: str, api_key: str, model: str, prompt: str, timeout: int) -> Optional[str]:
    req = urllib.request.Request(
        url,
        data=json.dumps({
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 300,
            "temperature": 0.2,
        }).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "jobmaxxxxing/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices", [])
        if choices:
            out = choices[0].get("message", {}).get("content", "").strip()
            out = re.sub(r"<think>.*?</think>", "", out, flags=re.DOTALL).strip()
            if out and not _is_error_response(out):
                return out
    return None


def _query_gemini_direct(api_key: str, prompt: str, timeout: int) -> Optional[str]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 180, "temperature": 0.2},
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        cands = data.get("candidates", [])
        if cands:
            parts = cands[0].get("content", {}).get("parts", [])
            out = "".join(p.get("text", "") for p in parts).strip()
            if out and not _is_error_response(out):
                return out
    return None


def _query_hermes_gateway(prompt: str, timeout: int = 4) -> Optional[str]:
    """Query fast direct LLM providers first with circuit-breaking on failed keys."""
    cache = _load_cache()
    ck = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:16]
    if ck in cache and not _is_error_response(cache[ck]):
        return cache[ck]

    providers = [
        ("GROQ_API_KEY", lambda k: _post_openai_chat("https://api.groq.com/openai/v1/chat/completions", k, "qwen/qwen3.8-27b", prompt, timeout)),
        ("DEEPSEEK_API_KEY", lambda k: _post_openai_chat("https://api.deepseek.com/v1/chat/completions", k, "deepseek-chat", prompt, timeout)),
        ("GOOGLE_API_KEY", lambda k: _query_gemini_direct(k, prompt, timeout)),
    ]
    for env_name, fn in providers:
        if env_name in _DEAD_PROVIDERS:
            continue
        key = _get_env(env_name)
        if not key:
            _DEAD_PROVIDERS.add(env_name)
            continue
        try:
            out = fn(key)
            if out and not _is_error_response(out):
                cache[ck] = out
                _save_cache()
                return out
        except Exception as exc:
            msg = str(exc)
            if any(code in msg for code in ("400", "401", "402", "403", "404", "429")):
                _DEAD_PROVIDERS.add(env_name)
            continue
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
    if "preferred name" in q:
        return profile.first_name
    if "pronounce" in q or "pronunciation" in q:
        return "Ayush is AH-yoosh; Kandwal is KUND-wahl."
    if (
        "full name" in q
        or "_systemfield_name" in q
        or q == "name"
        or (
            re.search(r"\bname\b", q)
            and not any(x in q for x in ("company", "employer", "organization", "school", "university", "college", "user", "last", "first", "middle", "legal"))
        )
    ):
        return profile.full_name
    if "email" in q:
        return profile.email
    if "phone" in q or "mobile" in q:
        return "7417939838" if local_phone_only else profile.phone
    if "github" in q:
        return profile.github
    if "linkedin" in q:
        return profile.linkedin or profile.github
    if "x profile" in q or "twitter" in q or "x.com" in q:
        return getattr(profile, "x_profile", "https://x.com/its_ayu5")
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
    if any(k in q for k in ("job title", "most recent title", "more recent job title", "current title")):
        return "Independent Full-Stack & ML Builder (Student)"
    if any(k in q for k in ("current company", "most recent employer", "current employer", "current or most recent employer", "organization", "employer")) or re.fullmatch(r"(company|org)(\s+question_\d+)?", q):
        return "Student — IIT Madras (Data Science) / IIT Patna (CS); independent builder"
    if "notice period" in q or "when can you start" in q or "start date" in q or "earliest" in q:
        return profile.notice_period
    if "salary" in q or "compensation" in q or "ctc" in q:
        return profile.salary_expectation
    if "referred" in q or "referral" in q:
        return "N/A"
    if "how did you hear" in q or "hear about" in q:
        return "Company Careers Page"
    if any(k in q for k in ("united states government", "u.s. government", "us government", "civilian or military", "post-government", "post government")):
        return "No, I am not a current or former civilian or military employee of the United States Government and have no post-government employment restrictions."
    if any(k in q for k in ("non-compete", "non-solicit", "restrictive", "if yes, please provide further explanation")):
        return f"N/A. I am not bound by any non-compete, non-solicitation, confidentiality, or employer agreement restricting work at {company or 'the company'}."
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
    if any(k in q for k in ("gender", "race", "ethnicity", "veteran", "disability", "hispanic", "pronoun", "sexual orientation", "transgender")):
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

    # Clearance / US Citizenship / EU-only / Government employment / Non-compete -> No
    if any(k in q for k in (
        "security clearance", "u.s. citizen", "us citizen", "itar", "export control",
        "eu or equivalent", "based in the us", "based in us", "based in europe",
        "united states government", "u.s. government", "civilian or military",
        "post-government", "non-compete", "non-solicit", "bound by", "restrict",
    )):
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
    if any(k in q for k in ("authorized", "eligible", "legally", "18 years", "agree", "consent", "privacy", "acknowledge", "relocat", "remote", "comfortable", "experience", "notetaker", "process your personal data", "worked for", "previously", "interviewed", "arbitration", "in-person", "in person")):
        want_no = any(k in q for k in ("previously", "worked for", "interviewed"))
        for i, opt in enumerate(options):
            ol = opt.strip().lower()
            if want_no and ol.startswith("no"):
                return i
            if not want_no and (ol.startswith("yes") or "i agree" in ol or "acknowledge" in ol or "consent" in ol or "i understand" in ol or "i will read" in ol):
                return i

    # Technical / Assessment MCQ: ask fast LLM if options look non-trivial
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
