"""Live multi-platform job & direct ATS discovery (LinkedIn Easy Apply, Greenhouse, Lever, Ashby, RemoteOK)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Set

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
LINKEDIN_STATE_PATH = HERMES_DIR / "state" / "jobmaxxxxing_linkedin_state.json"
CHROME_PROFILE_DIR = HERMES_DIR / "state" / "jobmaxxxxing_chrome_profile"
CHROME_PERSISTENT_IGNORE_ARGS = [
    "--enable-automation",
    "--password-store=basic",
    "--use-mock-keychain",
]
CLEAN_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def apply_stealth(context: Any) -> None:
    """Hide webdriver automation flag so LinkedIn and ATS bots do not revoke cookies."""
    try:
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
    except Exception:
        pass


def chrome_profile_has_li_at(profile_dir: Path = CHROME_PROFILE_DIR) -> bool:
    """Return True if Chrome's SQLite Cookies DB in profile_dir currently stores a LinkedIn li_at cookie."""
    db = profile_dir / "Default" / "Cookies"
    if not db.exists():
        return False
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{db}?immutable=1", uri=True)
        row = con.execute(
            "SELECT 1 FROM cookies WHERE host_key LIKE '%linkedin%' AND name='li_at' LIMIT 1"
        ).fetchone()
        con.close()
        return row is not None
    except Exception:
        return False


def is_chrome_profile_locked(profile_dir: Path = CHROME_PROFILE_DIR) -> bool:
    """Return True when an active Chrome process holds profile_dir's SingletonLock."""
    lock_link = profile_dir / "SingletonLock"
    if not lock_link.is_symlink():
        return False
    try:
        pid_str = os.readlink(lock_link).rsplit("-", 1)[-1]
        if pid_str.isdigit():
            os.kill(int(pid_str), 0)
            return True
    except ProcessLookupError:
        lock_link.unlink(missing_ok=True)
    except Exception:
        pass
    return False

INCLUDE_RE = re.compile(
    r"\b("
    r"software|swe|backend|front[- ]?end|full[- ]?stack|fullstack|"
    r"machine learning|ml|deep learning|ai engineer|ai researcher|applied scientist|"
    r"research scientist|research engineer|quantitative|quant|data scientist|"
    r"llm|nlp|computer vision|python|systems engineer|distributed systems|"
    r"platform engineer|infrastructure engineer|mlops|intern"
    r")\b",
    re.IGNORECASE,
)

EXCLUDE_RE = re.compile(
    r"\b("
    r"account executive|sales|recruiter|recruiting|talent|accounting|accountant|"
    r"counsel|legal|attorney|marketing|policy|communications|pr\b|hr\b|people partner|"
    r"designer|ux|ui\/ux|product manager|product lead|executive assistant|"
    r"controller|tax|payroll|compliance|support specialist|customer success|"
    r"nurse|physician|therapist|electrician|mechanic|driver"
    r")\b",
    re.IGNORECASE,
)

GREENHOUSE_BOARDS = [
    "discord", "cloudflare", "gitlab", "figma",
    "reddit", "checkr", "gusto", "affirm",
    "flexport", "faire", "twilio", "elastic",
    "mongodb", "anthropic", "togetherai", "scaleai",
    "vercel", "airtable", "coinbase", "datadog",
    "brex", "dropbox", "duolingo", "stripe",
    "databricks",
]

LEVER_BOARDS = [
    "palantir", "spotify", "zoox", "rigetti",
]

ASHBY_BOARDS = [
    "linear", "supabase", "ramp", "perplexity",
    "openai", "harvey", "elevenlabs", "notion",
]

LINKEDIN_SEARCH_QUERIES = [
    "Machine Learning Engineer",
    "Software Engineer Python",
    "AI Engineer",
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


# Host / brand → Greenhouse board slug for career-shell pages that only carry gh_jid.
CAREER_SHELL_BOARD_HINTS: Dict[str, str] = {
    "coinbase.com": "coinbase",
    "stripe.com": "stripe",
    "dropbox.com": "dropbox",
    "mongodb.com": "mongodb",
    "datadoghq.com": "datadog",
    "elastic.co": "elastic",
    "duolingo.com": "duolingo",
    "databricks.com": "databricks",
    "cloudflare.com": "cloudflare",
    "reddit.com": "reddit",
    "twilio.com": "twilio",
    "figma.com": "figma",
    "gitlab.com": "gitlab",
    "discord.com": "discord",
    "airtable.com": "airtable",
    "vercel.com": "vercel",
    "brex.com": "brex",
    "affirm.com": "affirm",
    "gusto.com": "gusto",
    "checkr.com": "checkr",
    "flexport.com": "flexport",
    "faire.com": "faire",
    "anthropic.com": "anthropic",
}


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
    # Career shells often only expose ?gh_jid=… without greenhouse host.
    if "gh_jid=" in u:
        return "greenhouse"
    return "generic"


def extract_gh_jid(url: str) -> str:
    """Pull Greenhouse job token from query string or common career path shapes."""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return ""
    qs = urllib.parse.parse_qs(parsed.query)
    for key in ("gh_jid", "gh_src", "token", "jobId", "job_id", "jid"):
        vals = qs.get(key) or []
        if vals and re.fullmatch(r"\d{5,}", str(vals[0])):
            return str(vals[0])
    # Path patterns: /jobs/123, /positions/123, /listing/123, /detail/123/
    m = re.search(
        r"/(?:jobs|positions|listing|detail|job|open-positions)/(?:job/)?(\d{5,})",
        parsed.path or "",
        re.IGNORECASE,
    )
    if m:
        return m.group(1)
    return ""


def _normalize_board_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "", (value or "").strip().lower())
    aliases = {
        "datadoghq": "datadog",
        "elasticsearch": "elastic",
        "togetherai": "togetherai",
        "scaleai": "scaleai",
    }
    return aliases.get(slug, slug)


def infer_greenhouse_board(url: str = "", company: str = "") -> str:
    """Best-effort Greenhouse board slug from company name or career-shell host."""
    company_slug = _normalize_board_slug(company)
    if company_slug in {_normalize_board_slug(b) for b in GREENHOUSE_BOARDS} or company_slug in {
        _normalize_board_slug(v) for v in CAREER_SHELL_BOARD_HINTS.values()
    }:
        # Prefer canonical board list spelling when available.
        for b in GREENHOUSE_BOARDS:
            if _normalize_board_slug(b) == company_slug:
                return b
        return company_slug

    host = ""
    try:
        host = (urllib.parse.urlparse(url).netloc or "").lower()
    except Exception:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    for suffix, board in CAREER_SHELL_BOARD_HINTS.items():
        if host == suffix or host.endswith("." + suffix):
            return board
    # jobs.<board>.com / careers.<board>.com leftovers
    m = re.match(r"^(?:jobs|careers|apply)\.([a-z0-9-]+)\.", host)
    if m:
        guess = _normalize_board_slug(m.group(1))
        for b in GREENHOUSE_BOARDS:
            if _normalize_board_slug(b) == guess:
                return b
        if guess:
            return guess
    return company_slug


def greenhouse_embed_url(board: str, gh_jid: str) -> str:
    board = (board or "").strip()
    gh_jid = (gh_jid or "").strip()
    if not board or not re.fullmatch(r"\d{5,}", gh_jid):
        return ""
    return f"https://job-boards.greenhouse.io/embed/job_app?for={urllib.parse.quote(board)}&token={gh_jid}"


def resolve_greenhouse_apply_url(url: str, company: str = "") -> str:
    """Rewrite career-shell / opaque GH links to the public Greenhouse embed application form.

    Coinbase/Stripe/Dropbox/etc. career pages often ship only `?gh_jid=` and never mount a
    submitable form in the shell document. Navigating straight to the Greenhouse embed avoids
    the no-submit FORM_INCOMPLETE dead-end.
    """
    raw = (url or "").strip()
    if not raw:
        return raw
    low = raw.lower()
    # Already on Greenhouse boards / embed — keep as-is (except force embed when only path jobs URL is flaky).
    if "greenhouse.io/embed/job_app" in low:
        return raw
    gh_jid = extract_gh_jid(raw)
    if not gh_jid:
        return raw
    board = infer_greenhouse_board(raw, company)
    if not board:
        return raw
    embed = greenhouse_embed_url(board, gh_jid)
    return embed or raw


def make_job_id(company: str, role_title: str, apply_url: str) -> str:
    raw = f"{company.strip().lower()}|{role_title.strip().lower()}|{apply_url.strip().lower()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def matches_target_role(title: str) -> bool:
    t = (title or "").strip()
    if not t:
        return False
    if EXCLUDE_RE.search(t):
        return False
    return bool(INCLUDE_RE.search(t))


def _fetch_json(url: str, timeout: int = 8) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_one_gh(slug: str, limit: int) -> List[JobTarget]:
    out: List[JobTarget] = []
    try:
        data = _fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        for item in data.get("jobs", []):
            title = str(item.get("title", "")).strip()
            url = str(item.get("absolute_url", "")).strip()
            if not title or not url or not matches_target_role(title):
                continue
            loc = str((item.get("location") or {}).get("name", ""))
            # Prefer Greenhouse embed over career-shell absolute_url (Coinbase/Stripe/Dropbox shells).
            apply_url = resolve_greenhouse_apply_url(url, company=slug)
            out.append(
                JobTarget(
                    make_job_id(slug, title, apply_url),
                    slug,
                    title,
                    apply_url,
                    "greenhouse",
                    "greenhouse_api",
                    location=loc,
                )
            )
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def _interleave(buckets: List[List[JobTarget]]) -> List[JobTarget]:
    out: List[JobTarget] = []
    idx = 0
    while True:
        progressed = False
        for b in buckets:
            if idx < len(b):
                out.append(b[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    return out


def fetch_greenhouse_jobs(boards: List[str] | None = None, limit_per_board: int = 4) -> List[JobTarget]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        buckets = list(ex.map(lambda s: _fetch_one_gh(s, limit_per_board), boards or GREENHOUSE_BOARDS))
    return _interleave(buckets)


def _fetch_one_lever(slug: str, limit: int) -> List[JobTarget]:
    out: List[JobTarget] = []
    try:
        items = _fetch_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
        if not isinstance(items, list):
            return out
        for item in items:
            title = str(item.get("text", "")).strip()
            url = str(item.get("applyUrl") or item.get("hostedUrl") or "").strip()
            if not title or not url or not matches_target_role(title):
                continue
            loc = str((item.get("categories") or {}).get("location", ""))
            out.append(JobTarget(make_job_id(slug, title, url), slug, title, url, "lever", "lever_api", location=loc, description=str(item.get("descriptionPlain", ""))[:1000]))
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def fetch_lever_jobs(boards: List[str] | None = None, limit_per_board: int = 4) -> List[JobTarget]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        buckets = list(ex.map(lambda s: _fetch_one_lever(s, limit_per_board), boards or LEVER_BOARDS))
    return _interleave(buckets)


def _fetch_one_ashby(slug: str, limit: int) -> List[JobTarget]:
    out: List[JobTarget] = []
    try:
        data = _fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        for item in data.get("jobs", []):
            title = str(item.get("title", "")).strip()
            url = str(item.get("applyUrl") or item.get("jobUrl") or "").strip()
            if not title or not url or not matches_target_role(title):
                continue
            loc = str(item.get("location", ""))
            out.append(JobTarget(make_job_id(slug, title, url), slug, title, url, "ashby", "ashby_api", location=loc))
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def fetch_ashby_jobs(boards: List[str] | None = None, limit_per_board: int = 4) -> List[JobTarget]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        buckets = list(ex.map(lambda s: _fetch_one_ashby(s, limit_per_board), boards or ASHBY_BOARDS))
    return _interleave(buckets)


def fetch_linkedin_easy_apply_jobs(queries: List[str] | None = None, max_jobs: int = 12) -> List[JobTarget]:
    """Search LinkedIn Easy Apply (f_AL=true) using persistent Chrome profile or saved storage_state."""
    if not CHROME_PROFILE_DIR.exists() and not LINKEDIN_STATE_PATH.exists():
        return []
    targets: List[JobTarget] = []
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            launch_args = ["--disable-blink-features=AutomationControlled"]
            use_profile = CHROME_PROFILE_DIR.exists() and chrome_profile_has_li_at(CHROME_PROFILE_DIR)
            if use_profile:
                if is_chrome_profile_locked(CHROME_PROFILE_DIR):
                    return []
                ctx = p.chromium.launch_persistent_context(
                    str(CHROME_PROFILE_DIR),
                    channel="chrome",
                    headless=True,
                    ignore_default_args=CHROME_PERSISTENT_IGNORE_ARGS,
                    args=launch_args,
                    viewport={"width": 1280, "height": 900},
                )
                browser = None
            elif LINKEDIN_STATE_PATH.exists():
                browser = p.chromium.launch(headless=True, args=launch_args)
                ctx = browser.new_context(
                    storage_state=str(LINKEDIN_STATE_PATH),
                    user_agent=CLEAN_USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                )
            else:
                return []
            apply_stealth(ctx)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(12000)

            seen_urls: Set[str] = set()
            for kw in (queries or LINKEDIN_SEARCH_QUERIES[:2]):
                if len(targets) >= max_jobs:
                    break
                search_url = (
                    "https://www.linkedin.com/jobs/search/?"
                    + urllib.parse.urlencode({"keywords": kw, "f_AL": "true", "f_TPR": "r604800", "sortBy": "DD"})
                )
                try:
                    page.goto(search_url, wait_until="domcontentloaded")
                    page.wait_for_timeout(2000)
                    if "/login" in page.url:
                        break
                    page.evaluate("""() => {
                        const pane = document.querySelector('.jobs-search-results-list, .scaffold-layout__list > div, [componentkey="SearchResultsMainContent"]');
                        if (pane) pane.scrollTop = pane.scrollHeight;
                    }""")
                    page.wait_for_timeout(800)
                    cards = page.evaluate("""() => {
                        const out = [];
                        const seen = new Set();
                        for (const card of document.querySelectorAll('[componentkey^="job-card-component-ref-"][role="button"], div[componentkey^="job-card-component-ref-"]')) {
                            const ckey = card.getAttribute('componentkey') || '';
                            const m = ckey.match(/job-card-component-ref-(\\d+)/);
                            if (!m) continue;
                            const url = 'https://www.linkedin.com/jobs/view/' + m[1] + '/';
                            if (seen.has(url)) continue;
                            seen.add(url);
                            const lines = (card.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                            if (!lines.length) continue;
                            // SDUI cards duplicate title on line 0 (with "Selected, " / "(Verified job)") and line 1 (clean title)
                            const rawTitle = (lines.length >= 3 ? lines[1] : lines[0])
                                .replace(/^Selected,\\s*/i, '')
                                .replace(/\\s*\\(Verified job\\)$/i, '')
                                .trim();
                            const company = lines.length >= 3 ? lines[2] : (lines[1] || 'LinkedIn Employer');
                            out.push({url, title: rawTitle, lines: [company, ...lines]});
                        }
                        for (const a of document.querySelectorAll('a[href*="/jobs/view/"]')) {
                            const href = a.href.split('?')[0];
                            if (seen.has(href)) continue;
                            seen.add(href);
                            const card = a.closest('li, div[data-job-id], .job-card-container') || a.parentElement;
                            const lines = (card ? card.innerText : a.innerText).split('\\n').map(s => s.trim()).filter(Boolean);
                            out.push({url: href, title: (a.innerText || lines[0] || '').trim(), lines: lines.slice(0, 4)});
                        }
                        return out;
                    }""")
                    for c in cards:
                        u = c.get("url", "")
                        if not u or u in seen_urls:
                            continue
                        seen_urls.add(u)
                        title = c.get("title") or (c.get("lines") or [""])[0]
                        lines = [l for l in (c.get("lines") or []) if l != title]
                        company = lines[0] if lines else "LinkedIn Employer"
                        if not title or not matches_target_role(title):
                            continue
                        targets.append(JobTarget(make_job_id(company, title, u), company, title, u, "linkedin", "linkedin_easy_apply"))
                        if len(targets) >= max_jobs:
                            break
                except Exception:
                    continue
            ctx.close()
            if browser:
                browser.close()
    except Exception:
        pass
    return targets


def fetch_remoteok_ats_jobs(limit: int = 30) -> List[JobTarget]:
    """Pull only direct ATS apply_url entries from RemoteOK (avoid listing wrapper pages)."""
    targets: List[JobTarget] = []
    try:
        data = _fetch_json("https://remoteok.com/api")
        for item in data[1 : limit + 1]:
            title = str(item.get("position", "")).strip()
            company = str(item.get("company", "")).strip()
            url = str(item.get("apply_url") or "").strip()
            if not title or not company or not url or "remoteok.com" in url.lower() or not matches_target_role(title):
                continue
            ats = detect_ats_type(url)
            if ats == "generic":
                continue
            targets.append(JobTarget(make_job_id(company, title, url), company, title, url, ats, "remoteok_ats", description=str(item.get("description", ""))[:1000]))
    except Exception:
        pass
    return targets


def fetch_internet_wide_jobs(limit: int = 80) -> List[JobTarget]:
    """Pull live tech/AI/ML roles from internet-wide feeds (Himalayas, Remotive, Arbeitnow)."""
    targets: List[JobTarget] = []
    seen_urls: Set[str] = set()

    def _add(company: str, title: str, url: str, source: str, desc: str = "") -> None:
        if not title or not company or not url or url in seen_urls or not matches_target_role(title):
            return
        ats = detect_ats_type(url)
        if ats == "generic":
            return
        seen_urls.add(url)
        targets.append(JobTarget(make_job_id(company, title, url), company, title, url, ats, source, description=desc[:1000]))

    try:
        data = _fetch_json("https://himalayas.app/jobs/api?limit=50")
        for item in data.get("jobs", []):
            url = str(item.get("applicationLink") or item.get("guid") or "").strip()
            _add(str(item.get("companyName", "")).strip(), str(item.get("title", "")).strip(), url, "himalayas", str(item.get("excerpt", "")))
    except Exception:
        pass

    try:
        data = _fetch_json("https://remotive.com/api/remote-jobs?category=software-dev&limit=50")
        for item in data.get("jobs", []):
            url = str(item.get("url") or "").strip()
            _add(str(item.get("company_name", "")).strip(), str(item.get("title", "")).strip(), url, "remotive", str(item.get("description", "")))
    except Exception:
        pass

    try:
        data = _fetch_json("https://www.arbeitnow.com/api/job-board-api")
        for item in data.get("data", [])[:120]:
            url = str(item.get("url") or "").strip()
            _add(str(item.get("company_name", "")).strip(), str(item.get("title", "")).strip(), url, "arbeitnow", str(item.get("description", "")))
    except Exception:
        pass

    return targets[:limit]


def discover_live_jobs(seen_ids: Set[str], max_results: int = 70, include_linkedin: bool = True) -> List[JobTarget]:
    """Gather live jobs across Ashby, Lever, Greenhouse, LinkedIn Easy Apply, RemoteOK, and internet-wide feeds."""
    buckets: List[List[JobTarget]] = []
    if include_linkedin:
        buckets.append(fetch_linkedin_easy_apply_jobs(max_jobs=15))
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        f_ashby = ex.submit(fetch_ashby_jobs, None, 4)
        f_lever = ex.submit(fetch_lever_jobs, None, 4)
        f_gh = ex.submit(fetch_greenhouse_jobs, None, 4)
        f_rok = ex.submit(fetch_remoteok_ats_jobs, 40)
        f_web = ex.submit(fetch_internet_wide_jobs, 80)
        buckets.extend([f_gh.result(), f_ashby.result(), f_lever.result(), f_rok.result(), f_web.result()])

    deduped: List[JobTarget] = []
    local_seen: Set[str] = set(seen_ids)
    idx = 0
    while len(deduped) < max_results:
        progressed = False
        for bucket in buckets:
            if idx < len(bucket):
                progressed = True
                job = bucket[idx]
                if job.job_id not in local_seen:
                    local_seen.add(job.job_id)
                    deduped.append(job)
                    if len(deduped) >= max_results:
                        break
        if not progressed:
            break
        idx += 1
    return deduped
