"""Real Playwright ATS form filler, LinkedIn Easy Apply walker, and submission verifier."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import Locator, Page, sync_playwright

from jobmaxxxxing.profile import CandidateProfile, select_resume_pdf
from jobmaxxxxing.solver import answer_text_question, choose_option
from jobmaxxxxing.sources import (
    CHROME_PERSISTENT_IGNORE_ARGS,
    CHROME_PROFILE_DIR,
    LINKEDIN_STATE_PATH,
    JobTarget,
    is_chrome_profile_locked,
)

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
RECEIPTS_DIR = HERMES_DIR / "state" / "receipts"

CONFIRMATION_PHRASES = (
    "thank you for applying",
    "application has been submitted",
    "application submitted",
    "we've received your application",
    "we have received your application",
    "we received your application",
    "thanks for applying",
    "successfully submitted",
    "your application was sent",
    "application sent",
    "application received",
)


@dataclass
class ApplicationResult:
    job_id: str
    company: str
    role_title: str
    apply_url: str
    ats_type: str
    status: str  # APPLIED | ALREADY_APPLIED | BLOCKED_CAPTCHA | NEEDS_AUTH | FORM_INCOMPLETE | FAILED
    confirmation_excerpt: str = ""
    receipt_screenshot: str = ""
    resume_used: str = ""
    error: str = ""


def _page_has_blocking_captcha(page: Page) -> bool:
    """Detect only real interactive CAPTCHA / human-verification gates, ignoring passive corner badges."""
    try:
        for sel in ("iframe[src*='recaptcha'][src*='bframe']", "iframe[src*='turnstile']", "#challenge-form", "#security-input-0"):
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible(timeout=500):
                if sel == "#security-input-0":
                    return True
                box = loc.first.bounding_box()
                if box and box["width"] > 120 and box["height"] > 100:
                    return True

        body_lower = page.inner_text("body", timeout=1500).lower()
        if "confirm you're a human" in body_lower or "enter the 8-character code" in body_lower:
            return True

        form_inputs = page.locator("input:visible, textarea:visible, select:visible, input[type='file']").count()
        if form_inputs == 0:
            if any(p in body_lower for p in ("verify you are human", "just a moment...", "checking your browser")):
                return True
    except Exception:
        pass
    return False


def _extract_confirmation(page: Page) -> Optional[str]:
    try:
        body_text = page.inner_text("body", timeout=2000)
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


def _get_field_hint(page: Page, el: Locator) -> str:
    el_id = el.get_attribute("id", timeout=500) or ""
    label_text = ""
    if el_id:
        lbl = page.locator(f"label[for='{el_id}']")
        if lbl.count() > 0:
            try:
                label_text = lbl.first.inner_text(timeout=500)
            except Exception:
                pass
    if not label_text:
        try:
            label_text = el.evaluate("""el => {
                const wrap = el.closest('label, .field, .application-field, .application-question, [data-field], .jobs-easy-apply-form-element, fieldset, li');
                if (!wrap) return '';
                const lbl = wrap.querySelector('label, legend, .label, .application-label, .fb-dash-form-element__label');
                return lbl ? lbl.innerText : wrap.innerText.split('\\n')[0];
            }""", timeout=500)
        except Exception:
            pass
    return " ".join(filter(None, [
        label_text,
        el.get_attribute("aria-label", timeout=500) or "",
        el.get_attribute("placeholder", timeout=500) or "",
        el.get_attribute("name", timeout=500) or "",
        el_id,
    ])).strip()


def _fill_comboboxes(page: Page, profile: CandidateProfile) -> None:
    """Handle React-Select / ARIA combobox dropdowns and Lever/Greenhouse location autocompletes."""
    # Lever #location-input autocomplete handling (requires keystrokes, not instant .fill)
    loc_input = page.locator("#location-input:visible")
    if loc_input.count() > 0:
        try:
            if not loc_input.first.input_value(timeout=500).strip():
                loc_input.first.click(timeout=1500)
                loc_input.first.press_sequentially("Bengaluru", delay=40)
                page.wait_for_timeout(1200)
                sugg = page.locator(".dropdown-results div:visible, .dropdown-results li:visible, [role='option']:visible")
                if sugg.count() > 0:
                    sugg.first.click(timeout=1500)
                    page.wait_for_timeout(200)
        except Exception:
            pass

    cbs = page.locator("[role='combobox']:visible")
    for i in range(cbs.count()):
        cb = cbs.nth(i)
        try:
            already = cb.evaluate("""el => {
                const ctrl = el.closest('[class*="control"], [class*="select"]');
                const sv = ctrl ? ctrl.querySelector('[class*="singleValue"]') : null;
                return Boolean(sv && sv.innerText && sv.innerText.trim());
            }""", timeout=500)
            if already:
                continue
        except Exception:
            pass
        try:
            hint = _get_field_hint(page, cb)
            hl = hint.lower()
            search_prefix = ""
            if "country" in hl:
                search_prefix = "India"
            elif "location" in hl or "city" in hl:
                search_prefix = "Bengaluru"
            elif "school" in hl or "university" in hl:
                search_prefix = "Indian Institute of Technology Madras"
            elif "degree" in hl:
                search_prefix = "Bachelor"
            elif "discipline" in hl or "major" in hl:
                search_prefix = "Data Science"

            cb.click(timeout=1500)
            if search_prefix:
                cb.fill(search_prefix, timeout=1500)
                page.wait_for_timeout(800)
            else:
                page.wait_for_timeout(300)

            opts_loc = page.locator("[role='option']:visible, [class*='option']:visible")
            if opts_loc.count() > 0:
                opts = [opts_loc.nth(k).inner_text(timeout=500).strip() for k in range(min(opts_loc.count(), 15))]
                idx = choose_option(hint, opts, profile)
                opts_loc.nth(idx).click(timeout=1500)
                page.wait_for_timeout(200)
            else:
                page.keyboard.press("Escape")
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass


def _fill_radiogroups(page: Page, profile: CandidateProfile) -> None:
    """Handle all radio button groups (by name) AND Ashby Yes/No button pairs."""
    radios = page.locator("input[type='radio']:visible")
    by_name: Dict[str, List[Locator]] = {}
    for i in range(radios.count()):
        r = radios.nth(i)
        try:
            name = r.get_attribute("name", timeout=500) or f"anon_{i}"
            by_name.setdefault(name, []).append(r)
        except Exception:
            continue

    for _name, group in by_name.items():
        try:
            if any(r.is_checked(timeout=500) for r in group):
                continue
            q_text = group[0].evaluate("""el => {
                const wrap = el.closest('fieldset, [role="radiogroup"], .application-question, li, div[class*="question"]');
                return wrap ? wrap.innerText.split('\\n')[0].trim() : '';
            }""", timeout=500)
            opt_labels: List[str] = []
            for r in group:
                lbl = r.evaluate("""el => {
                    if (el.id) {
                        const l = document.querySelector(`label[for="${el.id}"]`);
                        if (l) return l.innerText.trim();
                    }
                    const p = el.closest('label');
                    return p ? p.innerText.trim() : (el.value || '');
                }""", timeout=500)
                opt_labels.append(lbl or "Option")
            chosen = choose_option(q_text, opt_labels, profile)
            group[chosen].check(force=True, timeout=1500)
        except Exception:
            continue

    # Ashby-style <button>Yes</button><button>No</button> toggle pairs (with or without type='button')
    try:
        yes_btns = page.locator("button:visible:text-is('Yes')")
        for i in range(yes_btns.count()):
            yb = yes_btns.nth(i)
            try:
                pair_info = yb.evaluate("""btn => {
                    const p = btn.parentElement;
                    if (!p) return null;
                    const btns = [...p.querySelectorAll('button')].map(b => b.innerText.trim());
                    if (!btns.includes('Yes') || !btns.includes('No')) return null;
                    const wrap = p.closest('div[class*="field"], fieldset, div');
                    const q = wrap ? wrap.innerText.split('\\n')[0].trim() : '';
                    const anyPressed = [...p.querySelectorAll('button')].some(b => b.getAttribute('aria-pressed') === 'true' || b.getAttribute('data-selected') === 'true');
                    return {q, anyPressed};
                }""", timeout=500)
                if not pair_info or pair_info.get("anyPressed"):
                    continue
                chosen = choose_option(pair_info.get("q", ""), ["Yes", "No"], profile)
                target_txt = "Yes" if chosen == 0 else "No"
                yb.locator("..").locator(f"button:text-is('{target_txt}')").first.click(timeout=1500)
            except Exception:
                continue
    except Exception:
        pass


def _fill_generic_fields(page: Page, job: JobTarget, profile: CandidateProfile, resume_pdf: Optional[Path]) -> None:
    """Fill file upload, text/number/textarea inputs, selects, comboboxes, radios, and checkboxes."""
    if resume_pdf and resume_pdf.exists():
        file_inputs = page.locator("input[type='file']")
        if file_inputs.count() > 0:
            try:
                file_inputs.first.set_input_files(str(resume_pdf), timeout=3000)
                page.wait_for_timeout(1200)
            except Exception:
                pass

    has_country_cb = page.locator("[role='combobox'][id='country'], [role='combobox'][aria-label='Country']").count() > 0

    inputs = page.locator("input:visible, textarea:visible")
    for i in range(inputs.count()):
        el = inputs.nth(i)
        try:
            itype = (el.get_attribute("type", timeout=500) or "text").lower()
            role = (el.get_attribute("role", timeout=500) or "").lower()
            el_id = (el.get_attribute("id", timeout=500) or "").lower()
            if itype in ("hidden", "submit", "button", "file", "checkbox", "radio", "reset", "image") or role == "combobox" or el_id == "location-input":
                continue
            current_val = el.input_value(timeout=500)
            if current_val and current_val.strip():
                continue
            hint = _get_field_hint(page, el)
            if not hint:
                continue
            is_num = itype == "number" or (el.get_attribute("inputmode", timeout=500) == "numeric")
            ans = answer_text_question(
                hint,
                profile,
                job.company,
                job.role_title,
                numeric_only=is_num,
                local_phone_only=has_country_cb,
            )
            el.fill(ans, timeout=1500)
        except Exception:
            continue

    selects = page.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            hint = _get_field_hint(page, sel)
            opts = sel.locator("option").all_inner_texts()
            if len(opts) <= 1:
                continue
            chosen_idx = choose_option(hint, opts, profile)
            if chosen_idx == 0 and opts[0].strip().lower() in ("select...", "select", "select an option", "--", "choose...", ""):
                chosen_idx = 1 if len(opts) > 1 else 0
            sel.select_option(index=chosen_idx, timeout=1500)
        except Exception:
            continue

    _fill_comboboxes(page, profile)
    _fill_radiogroups(page, profile)

    checkboxes = page.locator("input[type='checkbox']:visible")
    for i in range(checkboxes.count()):
        cb = checkboxes.nth(i)
        try:
            hint = _get_field_hint(page, cb).lower()
            if "follow" in hint and cb.is_checked(timeout=500):
                cb.uncheck(timeout=1500)
                continue
            if not cb.is_checked(timeout=500):
                if any(k in hint for k in ("agree", "consent", "privacy", "acknowledge", "terms", "certify", "notetaker", "process")) or cb.get_attribute("required", timeout=500) is not None:
                    cb.check(force=True, timeout=1500)
        except Exception:
            continue


def _click_submit(page: Page) -> bool:
    for sel in (
        "#btn-submit:visible",
        "button[type='submit']:visible",
        "input[type='submit']:visible",
        "button:has-text('Submit application'):visible",
        "button:has-text('Submit Application'):visible",
        "button:has-text('SUBMIT APPLICATION'):visible",
        "button:has-text('Submit'):visible",
    ):
        loc = page.locator(sel)
        if loc.count() > 0:
            try:
                loc.first.click(timeout=3000)
                return True
            except Exception:
                continue
    return False


def _apply_linkedin_easy_apply(page: Page, job: JobTarget, profile: CandidateProfile, resume_pdf: Optional[Path]) -> ApplicationResult:
    """Walk LinkedIn's multi-step Easy Apply modal and verify submission confirmation."""
    resume_str = str(resume_pdf) if resume_pdf else ""
    if "/login" in page.url or page.locator("button:has-text('Sign in'):visible, a:has-text('Sign in'):visible").count() > 0:
        return ApplicationResult(
            job_id=job.job_id,
            company=job.company,
            role_title=job.role_title,
            apply_url=job.apply_url,
            ats_type="linkedin",
            status="NEEDS_AUTH",
            resume_used=resume_str,
            error="LinkedIn session expired or logged out; re-run --linkedin-login.",
        )

    import re as _re
    header_txt = ""
    hdr = page.locator(".jobs-unified-top-card, .job-details-jobs-unified-top-card__container--two-pane, .artdeco-inline-feedback")
    if hdr.count() > 0:
        try:
            header_txt = hdr.first.inner_text(timeout=1000).lower()
        except Exception:
            pass
    if _re.search(r"\bapplied\s+(?:just now|\d+\s+(?:second|minute|hour|day|week|month)s?\s+ago)\b", header_txt):
        return ApplicationResult(
            job_id=job.job_id,
            company=job.company,
            role_title=job.role_title,
            apply_url=job.apply_url,
            ats_type="linkedin",
            status="ALREADY_APPLIED",
            resume_used=resume_str,
        )

    easy_btn = page.locator("button.jobs-apply-button:visible, button:has-text('Easy Apply'):visible")
    if easy_btn.count() == 0:
        return ApplicationResult(
            job_id=job.job_id,
            company=job.company,
            role_title=job.role_title,
            apply_url=job.apply_url,
            ats_type="linkedin",
            status="FORM_INCOMPLETE",
            resume_used=resume_str,
            error="No Easy Apply button found on LinkedIn job page.",
        )

    easy_btn.first.click(timeout=4000)
    page.wait_for_timeout(1500)
    if page.locator(".jobs-easy-apply-modal:visible, [role='dialog']:visible").count() == 0:
        try:
            easy_btn.first.click(timeout=2500)
            page.wait_for_timeout(1500)
        except Exception:
            pass

    for _step in range(12):
        _fill_generic_fields(page, job, profile, resume_pdf)

        submit_btn = page.locator("button[aria-label*='Submit application']:visible, button:has-text('Submit application'):visible")
        if submit_btn.count() > 0:
            submit_btn.first.click(timeout=4000)
            page.wait_for_timeout(3000)
            conf = _extract_confirmation(page)
            if conf:
                shot_path = RECEIPTS_DIR / f"{job.job_id}.png"
                page.screenshot(path=str(shot_path), full_page=False)
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type="linkedin",
                    status="APPLIED",
                    confirmation_excerpt=conf,
                    receipt_screenshot=str(shot_path),
                    resume_used=resume_str,
                )

        next_btn = page.locator(
            "button[aria-label*='Continue to next step']:visible, "
            "button[aria-label*='Review your application']:visible, "
            "button:has-text('Review'):visible, "
            "button:has-text('Next'):visible"
        )
        if next_btn.count() == 0:
            break
        next_btn.first.click(timeout=4000)
        page.wait_for_timeout(1200)

        err_loc = page.locator(".artdeco-inline-feedback--error:visible")
        if err_loc.count() > 0:
            err_txt = " | ".join(err_loc.all_inner_texts())[:180]
            return ApplicationResult(
                job_id=job.job_id,
                company=job.company,
                role_title=job.role_title,
                apply_url=job.apply_url,
                ats_type="linkedin",
                status="FORM_INCOMPLETE",
                resume_used=resume_str,
                error=f"LinkedIn validation error: {err_txt}",
            )

    return ApplicationResult(
        job_id=job.job_id,
        company=job.company,
        role_title=job.role_title,
        apply_url=job.apply_url,
        ats_type="linkedin",
        status="FORM_INCOMPLETE",
        resume_used=resume_str,
        error="LinkedIn Easy Apply modal did not reach confirmation.",
    )


def apply_to_job(job: JobTarget, profile: CandidateProfile, headless: bool = True, timeout_ms: int = 15000) -> ApplicationResult:
    """Open job.apply_url in Playwright, fill the real ATS form, submit, and verify confirmation."""
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    resume_pdf = select_resume_pdf(job.role_title, job.description)
    resume_str = str(resume_pdf) if resume_pdf else ""

    if job.ats_type == "linkedin" and not CHROME_PROFILE_DIR.exists() and not LINKEDIN_STATE_PATH.exists():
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
            launch_args = ["--disable-blink-features=AutomationControlled"]
            browser = None
            if job.ats_type == "linkedin" and CHROME_PROFILE_DIR.exists():
                if is_chrome_profile_locked(CHROME_PROFILE_DIR):
                    return ApplicationResult(
                        job_id=job.job_id,
                        company=job.company,
                        role_title=job.role_title,
                        apply_url=job.apply_url,
                        ats_type=job.ats_type,
                        status="NEEDS_AUTH",
                        resume_used=resume_str,
                        error="LinkedIn login Chrome window is still open; quit that window (Cmd+Q) after signing in.",
                    )
                context = p.chromium.launch_persistent_context(
                    str(CHROME_PROFILE_DIR),
                    channel="chrome",
                    headless=headless,
                    ignore_default_args=CHROME_PERSISTENT_IGNORE_ARGS,
                    args=launch_args,
                    viewport={"width": 1280, "height": 900},
                )
                page = context.pages[0] if context.pages else context.new_page()
            else:
                try:
                    browser = p.chromium.launch(headless=headless, args=launch_args)
                except Exception:
                    browser = p.chromium.launch(channel="chrome", headless=headless, args=launch_args)
                ctx_kwargs: Dict[str, Any] = {"viewport": {"width": 1280, "height": 900}}
                if job.ats_type == "linkedin" and LINKEDIN_STATE_PATH.exists():
                    ctx_kwargs["storage_state"] = str(LINKEDIN_STATE_PATH)
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()

            page.set_default_timeout(timeout_ms)
            page.goto(job.apply_url, wait_until="domcontentloaded")
            page.wait_for_timeout(1800)

            if _page_has_blocking_captcha(page):
                context.close()
                if browser:
                    browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="BLOCKED_CAPTCHA",
                    resume_used=resume_str,
                    error="Form gated by interactive CAPTCHA / anti-bot challenge.",
                )

            if job.ats_type == "linkedin":
                res = _apply_linkedin_easy_apply(page, job, profile, resume_pdf)
                context.close()
                if browser:
                    browser.close()
                return res

            if page.locator("input[type='file'], input[type='email'], input[name*='email' i]").count() == 0:
                apply_btn = page.locator("a:has-text('Apply'):visible, button:has-text('Apply'):visible")
                if apply_btn.count() > 0:
                    try:
                        apply_btn.first.click(timeout=3000)
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass

            _fill_generic_fields(page, job, profile, resume_pdf)

            if _page_has_blocking_captcha(page):
                context.close()
                if browser:
                    browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="BLOCKED_CAPTCHA",
                    resume_used=resume_str,
                    error="Interactive CAPTCHA challenge appeared before submit.",
                )

            submitted = _click_submit(page)
            if not submitted:
                context.close()
                if browser:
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

            page.wait_for_timeout(4500)
            if _page_has_blocking_captcha(page):
                context.close()
                if browser:
                    browser.close()
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type=job.ats_type,
                    status="BLOCKED_CAPTCHA",
                    resume_used=resume_str,
                    error="Interactive CAPTCHA / verification triggered on submit.",
                )

            confirmation = _extract_confirmation(page)
            if confirmation:
                shot_path = RECEIPTS_DIR / f"{job.job_id}.png"
                page.screenshot(path=str(shot_path), full_page=False)
                context.close()
                if browser:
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

            context.close()
            if browser:
                browser.close()
            return ApplicationResult(
                job_id=job.job_id,
                company=job.company,
                role_title=job.role_title,
                apply_url=job.apply_url,
                ats_type=job.ats_type,
                status="FORM_INCOMPLETE",
                resume_used=resume_str,
                error="Submit clicked but no confirmation message detected.",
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
