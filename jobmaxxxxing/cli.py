"""CLI entrypoint for jobmaxxxxing — real-time job discovery + verified form submission."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

from jobmaxxxxing.applicator import ApplicationResult, apply_to_job
from jobmaxxxxing.profile import CandidateProfile
from jobmaxxxxing.sources import (
    CHROME_PERSISTENT_IGNORE_ARGS,
    CHROME_PROFILE_DIR,
    LINKEDIN_STATE_PATH,
    discover_live_jobs,
    is_chrome_profile_locked,
)

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
STATE_DIR = HERMES_DIR / "state"
LEDGER_PATH = STATE_DIR / "APPLICATIONS_LEDGER.json"
SEEN_PATH = STATE_DIR / "jobmaxxxxing_seen.json"


def _load_list(path: Path) -> List[Dict[str, Any]]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _interactive_linkedin_login() -> int:
    import shutil
    import subprocess
    import time

    CHROME_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    LINKEDIN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if is_chrome_profile_locked(CHROME_PROFILE_DIR):
        print(f"Chrome login window for {CHROME_PROFILE_DIR} is already open. Finish signing in there, then quit it (Cmd+Q).")
        return 0

    mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    chrome_bin = str(mac_chrome) if mac_chrome.exists() else (
        shutil.which("google-chrome") or shutil.which("chromium")
    )
    if chrome_bin:
        # Launch stock Chrome with ZERO Playwright/CDP flags so Google OAuth
        # ("Continue with Google") never rejects it as an insecure/automated browser.
        proc = subprocess.Popen([
            chrome_bin,
            f"--user-data-dir={CHROME_PROFILE_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            "https://www.linkedin.com/login",
        ])
        print(
            f"Opened stock Google Chrome (PID {proc.pid}) with profile {CHROME_PROFILE_DIR}.\n"
            "Sign into LinkedIn (including Continue with Google), then quit that Chrome window (Cmd+Q).",
            flush=True,
        )
        proc.wait()
        print(f"Saved persistent Chrome LinkedIn profile at {CHROME_PROFILE_DIR}")
        return 0

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        launch_kwargs = {
            "headless": False,
            "ignore_default_args": CHROME_PERSISTENT_IGNORE_ARGS,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        try:
            ctx = p.chromium.launch_persistent_context(str(CHROME_PROFILE_DIR), channel="chrome", **launch_kwargs)
        except Exception:
            ctx = p.chromium.launch_persistent_context(str(CHROME_PROFILE_DIR), **launch_kwargs)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.linkedin.com/login")
        print("Waiting up to 180s for LinkedIn login in the opened browser window...")
        deadline = time.time() + 180
        logged_in = False
        while time.time() < deadline:
            cookies = ctx.cookies("https://www.linkedin.com")
            if any(c.get("name") == "li_at" and c.get("value") for c in cookies):
                logged_in = True
                break
            time.sleep(1.5)
        if not logged_in:
            ctx.close()
            print("Timed out waiting for LinkedIn login.")
            return 1
        ctx.storage_state(path=str(LINKEDIN_STATE_PATH))
        ctx.close()
    print(f"Saved persistent Chrome LinkedIn session to {CHROME_PROFILE_DIR}")
    return 0


def run_jobmaxxxxing(max_apply: int = 10, max_attempts: int = 30, dry_run: bool = False) -> int:
    profile = CandidateProfile.load()
    ledger = _load_list(LEDGER_PATH)
    seen_data = _load_list(SEEN_PATH)

    seen_ids: Set[str] = {str(x.get("id", "")) for x in ledger if x.get("id")}
    seen_ids.update(str(x.get("id", "")) for x in seen_data if x.get("id"))

    targets = discover_live_jobs(seen_ids=seen_ids, max_results=max_attempts)
    if dry_run:
        for t in targets:
            print(f"[DRY-RUN] {t.ats_type.upper()} | {t.company} — {t.role_title} | {t.apply_url}")
        return 0

    applied: List[ApplicationResult] = []
    blocked: List[ApplicationResult] = []

    for job in targets:
        if len(applied) >= max_apply:
            break
        res = apply_to_job(job, profile, headless=True)
        seen_data.append({
            "id": res.job_id,
            "company": res.company,
            "role_title": res.role_title,
            "apply_url": res.apply_url,
            "status": res.status,
            "checked_at": datetime.datetime.now().astimezone().isoformat(),
        })
        if res.status == "APPLIED":
            applied.append(res)
            ledger.append({
                "id": res.job_id,
                "company": res.company,
                "role_title": res.role_title,
                "apply_url": res.apply_url,
                "ats_type": res.ats_type,
                "submitted_at": datetime.datetime.now().astimezone().isoformat(),
                "receipt_screenshot": res.receipt_screenshot,
                "confirmation_excerpt": res.confirmation_excerpt,
                "resume_path": res.resume_used,
                "status": "APPLIED",
            })
        else:
            blocked.append(res)

    _save_json(LEDGER_PATH, ledger)
    _save_json(SEEN_PATH, seen_data[-500:])

    # User-requested output: ONLY report where we actually applied (no scout fluff)
    if applied:
        print(f"Applied to {len(applied)} job(s):")
        for a in applied:
            print(f"- {a.company} | {a.role_title} | {a.apply_url} | Proof: {a.receipt_screenshot}")
    else:
        print("Applied to 0 jobs this run.")
        for b in blocked[:5]:
            print(f"  [{b.status}] {b.company} — {b.role_title}: {b.error}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="jobmaxxxxing — real-time ATS job application bot")
    parser.add_argument("--max-apply", type=int, default=10, help="Max verified applications per run")
    parser.add_argument("--max-attempts", type=int, default=30, help="Max ATS forms to attempt per run")
    parser.add_argument("--dry-run", action="store_true", help="List live ATS targets without submitting")
    parser.add_argument("--linkedin-login", action="store_true", help="Open browser to save LinkedIn session")
    args = parser.parse_args()

    if args.linkedin_login:
        return _interactive_linkedin_login()
    return run_jobmaxxxxing(max_apply=args.max_apply, max_attempts=args.max_attempts, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
