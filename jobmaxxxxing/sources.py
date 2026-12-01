"""Live job & direct ATS URL discovery across Greenhouse, Lever, Ashby, and RemoteOK."""

from __future__ import annotations

import hashlib
import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Set

ROLE_KEYWORDS = (
    "ai", "machine learning", "ml", "deep learning", "research", "quant",
    "data scientist", "software engineer", "backend", "full stack", "fullstack",
    "llm", "nlp", "computer vision", "python", "systems", "engineer", "intern",
)

# Public Greenhouse, Lever, and Ashby boards with direct ATS application forms
GREENHOUSE_BOARDS = [
    "anthropic", "scaleai", "databricks", "togetherai", "perplexityai",
    "modal", "cohere", "runwayml", "weightsandbiases", "figma",
    "stripe", "discord", "cloudflare", "gitlab",
]

LEVER_BOARDS = [
    "mistral", "palantir", "shieldai", "spotify", "netflix",
]

ASHBY_BOARDS = [
    "openai", "perplexity", "harvey", "cursor", "linear", "vercel", "supabase",
]


@dataclass
class JobTarget:
    job_id: str
    company: str
    role_title: str
    apply_url: str
    ats_type: str  # greenhouse | lever | ashby | linkedin | generic
    source: str
    description: str = ""
    location: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


def detect_ats_type(url: str) -> str:
    u = (url or "").lower()
    if "greenhouse.io" in u:
        return "greenhouse"
    if "lever.co" in u:
        return "lever"
    if "ashbyhq.com" in u:
        return "ashby"
    if "linkedin.com" in u:
        return "linkedin"
    return "generic"


def make_job_id(company: str, role_title: str, apply_url: str) -> str:
    raw = f"{company.strip().lower()}|{role_title.strip().lower()}|{apply_url.strip().lower()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _matches_target_role(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in ROLE_KEYWORDS)


def _fetch_json(url: str, timeout: int = 10) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_greenhouse_jobs(boards: List[str] | None = None, limit_per_board: int = 5) -> List[JobTarget]:
    targets: List[JobTarget] = []
    for slug in (boards or GREENHOUSE_BOARDS):
        try:
            data = _fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
            count = 0
            for item in data.get("jobs", []):
                title = str(item.get("title", "")).strip()
                url = str(item.get("absolute_url", "")).strip()
                if not title or not url or not _matches_target_role(title):
                    continue
                loc = str((item.get("location") or {}).get("name", ""))
                targets.append(JobTarget(
                    job_id=make_job_id(slug, title, url),
                    company=slug,
                    role_title=title,
                    apply_url=url,
                    ats_type="greenhouse",
                    source="greenhouse_api",
                    location=loc,
                ))
                count += 1
                if count >= limit_per_board:
                    break
        except Exception:
            continue
    return targets


def fetch_lever_jobs(boards: List[str] | None = None, limit_per_board: int = 5) -> List[JobTarget]:
    targets: List[JobTarget] = []
    for slug in (boards or LEVER_BOARDS):
        try:
            items = _fetch_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
            if not isinstance(items, list):
                continue
            count = 0
            for item in items:
                title = str(item.get("text", "")).strip()
                url = str(item.get("applyUrl") or item.get("hostedUrl") or "").strip()
                if not title or not url or not _matches_target_role(title):
                    continue
                loc = str((item.get("categories") or {}).get("location", ""))
                targets.append(JobTarget(
                    job_id=make_job_id(slug, title, url),
                    company=slug,
                    role_title=title,
                    apply_url=url,
                    ats_type="lever",
                    source="lever_api",
                    location=loc,
                    description=str(item.get("descriptionPlain", ""))[:1000],
                ))
                count += 1
                if count >= limit_per_board:
                    break
        except Exception:
            continue
    return targets


def fetch_ashby_jobs(boards: List[str] | None = None, limit_per_board: int = 5) -> List[JobTarget]:
    targets: List[JobTarget] = []
    for slug in (boards or ASHBY_BOARDS):
        try:
            data = _fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            count = 0
            for item in data.get("jobs", []):
                title = str(item.get("title", "")).strip()
                url = str(item.get("applyUrl") or item.get("jobUrl") or "").strip()
                if not title or not url or not _matches_target_role(title):
                    continue
                loc = str(item.get("location", ""))
                targets.append(JobTarget(
                    job_id=make_job_id(slug, title, url),
                    company=slug,
                    role_title=title,
                    apply_url=url,
                    ats_type="ashby",
                    source="ashby_api",
                    location=loc,
                ))
                count += 1
                if count >= limit_per_board:
                    break
        except Exception:
            continue
    return targets


def fetch_remoteok_jobs(limit: int = 20) -> List[JobTarget]:
    targets: List[JobTarget] = []
    try:
        data = _fetch_json("https://remoteok.com/api")
        for item in data[1 : limit + 1]:
            title = str(item.get("position", "")).strip()
            company = str(item.get("company", "")).strip()
            url = str(item.get("apply_url") or item.get("url") or "").strip()
            if not title or not company or not url or not _matches_target_role(title):
                continue
            targets.append(JobTarget(
                job_id=make_job_id(company, title, url),
                company=company,
                role_title=title,
                apply_url=url,
                ats_type=detect_ats_type(url),
                source="remoteok_api",
                description=str(item.get("description", ""))[:1000],
            ))
    except Exception:
        pass
    return targets


def discover_live_jobs(seen_ids: Set[str], max_results: int = 40) -> List[JobTarget]:
    """Gather live jobs across direct ATS boards + RemoteOK, excluding already-seen IDs."""
    pool: List[JobTarget] = []
    pool.extend(fetch_greenhouse_jobs(limit_per_board=3))
    pool.extend(fetch_lever_jobs(limit_per_board=3))
    pool.extend(fetch_ashby_jobs(limit_per_board=3))
    pool.extend(fetch_remoteok_jobs(limit=25))

    deduped: List[JobTarget] = []
    local_seen: Set[str] = set(seen_ids)
    for job in pool:
        if job.job_id in local_seen:
            continue
        local_seen.add(job.job_id)
        deduped.append(job)
        if len(deduped) >= max_results:
            break
    return deduped
