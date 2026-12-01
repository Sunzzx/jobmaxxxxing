"""Real Playwright ATS form filler, assessment handler, and submission verifier."""

from __future__ import annotations

import datetime
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import Page, sync_playwright

from jobmaxxxxing.profile import CandidateProfile, select_resume_pdf
from jobmaxxxxing.solver import answer_text_question, choose_option
from jobmaxxxxing.sources import JobTarget

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
RECEIPTS_DIR = HERMES_DIR / "state" / "receipts"
LINKEDIN_STATE_PATH = HERMES_DIR / "state" / "jobmaxxxxing_linkedin_state.json"

CONFIRMATION_PHRASES = (
    "thank you for applying",
    "application has been submitted",
    "application submitted",
    "we've received your application",
    "we have received your application",
    "thanks for applying",
    "successfully submitted",
    "your application was sent",
)

CAPTCHA_INDICATORS = (
    "verify you are human",
    "i'm not a robot",
    "recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "challenge-platform",
)


@dataclass
class ApplicationResult:
    job_id: str
    company: str
    role_title: str
    apply_url: str
    ats_type: str
    status: str  # APPLIED | BLOCKED_CAPTCHA | NEEDS_AUTH | FORM_INCOMPLETE | FAILED
    confirmation_excerpt: str = ""
    receipt_screenshot: str = ""
    resume_used: str = ""
    error: str = ""


def _page_has_captcha(page: Page) -> bool:
    try:
        html = page.content().lower()
        if any(ind in html for ind in CAPTCHA_INDICATORS):
            # Check if a visible captcha iframe/widget is actually present
            for sel in ("iframe[src*='recaptcha']", "iframe[src*='hcaptcha']", "iframe[src*='turnstile']", ".g-recaptcha", ".h-captcha"):
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return True
    except Exception:
        pass
    return False


def _extract_confirmation(page: Page) -> Optional[str]:
    try:
        body_text = page.inner_text("body")
        lower = body_text.lower()
        for phrase in CONFIRMATION_PHRASES:
            idx = lower.find(phrase)
            if idx != -1:
                start = max(0, idx - 40)
                end = min(len(body_text), idx + 140)
                return " ".join(body_text[start:end].split())
    except Exception:
        pass
    return None


def _fill_generic_fields(page: Page, job: JobTarget, profile: CandidateProfile, resume_pdf: Optional[Path]) -> None:
    """Fill visible text/email/tel/textarea/select/file fields using label/name/placeholder matching."""
    if resume_pdf and resume_pdf.exists():
        file_inputs = page.locator("input[type='file']")
        for i in range(min(file_inputs.count(), 2)):
            try:
                file_inputs.nth(i).set_input_files(str(resume_pdf))
            except Exception:
                pass

    inputs = page.locator("input:visible, textarea:visible")
    for i in range(inputs.count()):
        el = inputs.nth(i)
        try:
            itype = (el.get_attribute("type") or "text").lower()
            if itype in ("hidden", "submit", "button", "file", "checkbox", "radio", "reset", "image"):
                continue
            current_val = el.input_value()
            if current_val and current_val.strip():
                continue

            el_id = el.get_attribute("id") or ""
            label_text = ""
            if el_id:
                lbl = page.locator(f"label[for='{el_id}']")
                if lbl.count() > 0:
                    label_text = lbl.first.inner_text()
            hint = " ".join(filter(None, [
                label_text,
                el.get_attribute("aria-label") or "",
                el.get_attribute("placeholder") or "",
                el.get_attribute("name") or "",
                el_id,
            ])).strip()
            if not hint:
                continue
            ans = answer_text_question(hint, profile, job.company, job.role_title)
            el.fill(ans)
        except Exception:
            continue

    # Handle visible <select> dropdowns
    selects = page.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            sel_id = sel.get_attribute("id") or ""
            label_text = ""
            if sel_id:
                lbl = page.locator(f"label[for='{sel_id}']")
                if lbl.count() > 0:
                    label_text = lbl.first.inner_text()
            hint = " ".join(filter(None, [label_text, sel.get_attribute("aria-label") or "", sel.get_attribute("name") or ""]))
            opts = sel.locator("option").all_inner_texts()
            if len(opts) <= 1:
                continue
            chosen_idx = choose_option(hint, opts, profile)
            if chosen_idx == 0 and opts[0].strip().lower() in ("select...", "select", "--", "choose...", ""):
                chosen_idx = 1 if len(opts) > 1 else 0
            sel.select_option(index=chosen_idx)
        except Exception:
            continue

    # Check consent / privacy checkboxes if required
    checkboxes = page.locator("input[type='checkbox']:visible")
    for i in range(checkboxes.count()):
        cb = checkboxes.nth(i)
        try:
            if not cb.is_checked():
                cb_id = cb.get_attribute("id") or ""
                lbl_txt = ""
                if cb_id:
                    lbl = page.locator(f"label[for='{cb_id}']")
                    if lbl.count() > 0:
                        lbl_txt = lbl.first.inner_text().lower()
                if any(k in lbl_txt for k in ("agree", "consent", "privacy", "acknowledge", "terms", "certify")) or cb.get_attribute("required") is not None:
                    cb.check()
        except Exception:
            continue


def _click_submit(page: Page) -> bool:
    for sel in (
        "button[type='submit']:visible",
        "input[type='submit']:visible",
        "button:has-text('Submit application'):visible",
        "button:has-text('Submit Application'):visible",
        "button:has-text('Submit'):visible",
        "button:has-text('Apply'):visible",
    ):
        loc = page.locator(sel)
        if loc.count() > 0:
            try:
                loc.first.click(timeout=5000)
                return True
            except Exception:
                continue
    return False


def apply_to_job(job: JobTarget, profile: CandidateProfile, headless: bool = True, timeout_ms: int = 20000) -> ApplicationResult:
    """Open job.apply_url in Playwright, fill the real ATS form, submit, and verify confirmation."""
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    resume_pdf = select_resume_pdf(job.role_title, job.description)
    resume_str = str(resume_pdf) if resume_pdf else ""

    if job.ats_type == "linkedin" and not LINKEDIN_STATE_PATH.exists():
        return ApplicationResult(
            job_id=job.job_id,
            company=job.company,
            role_title=job.role_title,
            apply_url=job.apply_url,
            ats_type=job.ats_type,
            status="NEEDS_AUTH",
            resume_used=resume_str,
            error="LinkedIn login session missing. Run `jobmaxxxxing --linkedin-login` once.",
        )

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=headless)
            except Exception:
                browser = p.chromium.launch(channel="chrome", headless=headless)
            ctx_kwargs: Dict[str, Any] = {
                "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "viewport": {"width": 1280, "height": 900},
            }
            if job.ats_type == "linkedin" and LINKEDIN_STATE_PATH.exists():
                ctx_kwargs["storage_state"] = str(LINKEDIN_STATE_PATH)

            context = browser.new_context(**ctx_kwargs)
            page = context.new_page()
            page.set_default_timeout(timeout_ms)

            page.goto(job.apply_url, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)

            if _page_has_captcha(page):
                browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="BLOCKED_CAPTCHA",
                    resume_used=resume_str,
                    error="Form gated by CAPTCHA / human verification.",
                )

            # Some pages show a "Apply for this job" button before revealing the form
            if page.locator("input[type='file'], input[type='email'], input[name*='email' i]").count() == 0:
                apply_btn = page.locator("a:has-text('Apply'):visible, button:has-text('Apply'):visible")
                if apply_btn.count() > 0:
                    try:
                        apply_btn.first.click(timeout=5000)
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass

            _fill_generic_fields(page, job, profile, resume_pdf)

            if _page_has_captcha(page):
                browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="BLOCKED_CAPTCHA",
                    resume_used=resume_str,
                    error="CAPTCHA appeared before submission.",
                )

            submitted = _click_submit(page)
            if not submitted:
                browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="FORM_INCOMPLETE",
                    resume_used=resume_str,
                    error="No clickable submit button found on page.",
                )

            page.wait_for_timeout(3500)
            confirmation = _extract_confirmation(page)
            if confirmation:
                shot_path = RECEIPTS_DIR / f"{job.job_id}.png"
                page.screenshot(path=str(shot_path), full_page=False)
                browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="APPLIED",
                    confirmation_excerpt=confirmation,
                    receipt_screenshot=str(shot_path),
                    resume_used=resume_str,
                )

            browser.close()
            return ApplicationResult(
                job_id=job.job_id,
                company=job.company,
                role_title=job.role_title,
                apply_url=job.apply_url,
                ats_type=job.ats_type,
                status="FORM_INCOMPLETE",
                resume_used=resume_str,
                error="Submit clicked but no confirmation message detected (likely missing required custom field or CAPTCHA).",
            )
    except Exception as exc:
        return ApplicationResult(
            job_id=job.job_id,
            company=job.company,
            role_title=job.role_title,
            apply_url=job.apply_url,
            ats_type=job.ats_type,
            status="FAILED",
            resume_used=resume_str,
            error=str(exc)[:240],
        )
