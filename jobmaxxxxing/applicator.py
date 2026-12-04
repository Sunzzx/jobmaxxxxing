"""Real Playwright ATS form filler, LinkedIn Easy Apply walker, and submission verifier."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.sync_api import Locator, Page, sync_playwright

from jobmaxxxxing.otp import fetch_greenhouse_security_code
from jobmaxxxxing.profile import CandidateProfile, select_resume_pdf
from jobmaxxxxing.solver import answer_text_question, choose_option
from jobmaxxxxing.sources import (
    CHROME_PERSISTENT_IGNORE_ARGS,
    CHROME_PROFILE_DIR,
    CLEAN_USER_AGENT,
    LINKEDIN_STATE_PATH,
    JobTarget,
    apply_stealth,
    chrome_profile_has_li_at,
    is_chrome_profile_locked,
    resolve_greenhouse_apply_url,
)

HERMES_DIR = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
RECEIPTS_DIR = HERMES_DIR / "state" / "receipts"

CONFIRMATION_PHRASES = (
    "thank you for applying",
    "thank you for your application",
    "your application has been received",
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
    "application complete",
    "you applied",
    "you have applied",
    "thanks for your interest",
    "we'll be in touch",
    "we will be in touch",
    "submitted successfully",
)

VALIDATION_ERROR_SELECTORS = (
    "[aria-invalid='true']",
    ".field-error:visible",
    ".error-message:visible",
    ".error:visible",
    ".validation-error:visible",
    ".ashby-application-form-error:visible",
    ".application--error:visible",
    ".flash-error:visible",
    "[role='alert']:visible",
    ".artdeco-inline-feedback--error:visible",
    ".jobs-easy-apply-error:visible",
    "[data-test='error-message']:visible",
    ".helper-text.error:visible",
)

PLACEHOLDER_SELECT_VALUES = {
    "",
    "select",
    "select...",
    "select an option",
    "select one",
    "choose",
    "choose...",
    "choose an option",
    "--",
    "—",
    "please select",
    "please select...",
}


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


def _page_needs_email_verification(page: Page) -> bool:
    """Detect Greenhouse's 8-character email security code challenge."""
    try:
        for sel in ("#security-input-0", "input[id^='security-input']", "input[name*='security_code' i]"):
            sec_input = page.locator(sel)
            if sec_input.count() > 0 and sec_input.first.is_visible(timeout=500):
                return True
        body_lower = page.inner_text("body", timeout=1500).lower()
        if "enter the 8-character code" in body_lower or "security code field on your application" in body_lower:
            return True
    except Exception:
        pass
    return False


def _fill_greenhouse_security_code(page: Page, code: str) -> bool:
    """Fill Greenhouse's 8-character security code inputs (#security-input-0..7)."""
    if not code or len(code) != 8:
        return False
    try:
        second = page.locator("#security-input-1")
        if second.count() > 0 and second.first.is_visible(timeout=500):
            for idx, ch in enumerate(code):
                inp = page.locator(f"#security-input-{idx}")
                if inp.count() == 0:
                    return False
                inp.first.fill(ch, timeout=1500)
            return True
        first = page.locator("#security-input-0")
        if first.count() > 0 and first.first.is_visible(timeout=500):
            first.first.fill(code, timeout=1500)
            return True
    except Exception:
        return False
    return False


def _page_has_blocking_captcha(page: Page) -> bool:
    """Detect only real interactive CAPTCHA / human-verification gates, ignoring passive corner badges."""
    try:
        for sel in (
            "iframe[src*='recaptcha'][src*='bframe']",
            "iframe[src*='hcaptcha'][src*='challenge']",
            "iframe[src*='hcaptcha.com'][src*='frame=challenge']",
            "iframe[title*='hCaptcha challenge' i]",
            "iframe[src*='hcaptcha'][title*='challenge' i]",
            "iframe[src*='turnstile']",
            "#challenge-form",
        ):
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible(timeout=500):
                box = loc.first.bounding_box()
                if box and box["width"] > 120 and box["height"] > 100:
                    return True

        body_lower = page.inner_text("body", timeout=1500).lower()
        if "confirm you're a human" in body_lower:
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


def _page_says_already_applied(page: Page) -> bool:
    try:
        lower = page.inner_text("body", timeout=1500).lower()
    except Exception:
        return False
    markers = (
        "you have already applied",
        "already applied for this job",
        "already submitted an application",
        "application is already on file",
        "you've already applied",
    )
    return any(m in lower for m in markers)


def _collect_validation_errors(page: Page, limit: int = 6) -> str:
    """Capture visible validation banners and aria-invalid field labels post-submit."""
    chunks: List[str] = []
    try:
        err_locs = page.locator(", ".join(VALIDATION_ERROR_SELECTORS))
        count = min(err_locs.count(), limit)
        for i in range(count):
            try:
                txt = " ".join((err_locs.nth(i).inner_text(timeout=400) or "").split())
            except Exception:
                txt = ""
            if txt and txt.lower() not in {c.lower() for c in chunks}:
                chunks.append(txt)
    except Exception:
        pass
    try:
        invalids = page.locator("[aria-invalid='true'], :invalid")
        for i in range(min(invalids.count(), limit)):
            el = invalids.nth(i)
            try:
                hint = _get_field_hint(page, el)
            except Exception:
                hint = ""
            if hint and hint.lower() not in {c.lower() for c in chunks}:
                chunks.append(f"invalid:{hint[:80]}")
    except Exception:
        pass
    return " | ".join(chunks)[:240]


def _wait_for_resume_upload(page: Page, timeout_ms: int = 12000) -> None:
    """Block until Greenhouse/Ashby resume upload spinners settle."""
    deadline = time.time() + (timeout_ms / 1000.0)
    selectors = (
        "text=/UPLOADING/i",
        "text=/Uploading/i",
        "[class*='upload'][class*='progress']:visible",
        "[class*='spinner']:visible",
        "[aria-busy='true']:visible",
    )
    while time.time() < deadline:
        busy = False
        for sel in selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible(timeout=200):
                    busy = True
                    break
            except Exception:
                continue
        if not busy:
            return
        page.wait_for_timeout(400)


def _force_placeholder_selects(page: Page, profile: CandidateProfile) -> int:
    """Force native <select> still stuck on placeholder options to a real choice."""
    fixed = 0
    selects = page.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            current = (sel.input_value(timeout=400) or "").strip()
            selected_label = ""
            try:
                selected_label = sel.evaluate(
                    """el => {
                        const opt = el.options[el.selectedIndex];
                        return opt ? (opt.text || opt.label || '').trim() : '';
                    }""",
                    timeout=400,
                ) or ""
            except Exception:
                pass
            if current and selected_label.lower() not in PLACEHOLDER_SELECT_VALUES and current.lower() not in PLACEHOLDER_SELECT_VALUES:
                continue
            hint = _get_field_hint(page, sel)
            opts = sel.locator("option").all_inner_texts()
            if len(opts) <= 1:
                continue
            chosen_idx = choose_option(hint, opts, profile)
            if chosen_idx == 0 and opts[0].strip().lower() in PLACEHOLDER_SELECT_VALUES:
                chosen_idx = 1 if len(opts) > 1 else 0
            # Prefer non-placeholder even if choose_option returned a placeholder index
            for attempt in (chosen_idx, 1, 2, len(opts) - 1):
                if attempt is None or attempt < 0 or attempt >= len(opts):
                    continue
                if opts[attempt].strip().lower() in PLACEHOLDER_SELECT_VALUES:
                    continue
                sel.select_option(index=attempt, timeout=1500)
                fixed += 1
                break
        except Exception:
            continue
    return fixed


def _check_required_certify_boxes(page: Page) -> int:
    """Tick required certify/consent checkboxes that plain required scans miss."""
    checked = 0
    boxes = page.locator("input[type='checkbox']")
    for i in range(boxes.count()):
        cb = boxes.nth(i)
        try:
            if cb.is_checked(timeout=300):
                continue
            hint = _get_field_hint(page, cb).lower()
            required = (
                cb.get_attribute("required", timeout=300) is not None
                or cb.get_attribute("aria-required", timeout=300) == "true"
                or any(
                    k in hint
                    for k in (
                        "hereby certify",
                        "certify that",
                        "i agree",
                        "i acknowledge",
                        "consent",
                        "privacy",
                        "terms",
                        "not knowingly withheld",
                        "accurate and complete",
                        "true and complete",
                    )
                )
            )
            if not required:
                continue
            if "follow" in hint and "company" in hint:
                continue
            cb.check(force=True, timeout=1500)
            checked += 1
        except Exception:
            continue
    return checked


def _refill_after_validation(page: Page, job: JobTarget, profile: CandidateProfile, resume_pdf: Optional[Path]) -> None:
    """Targeted recovery after a submit/next validation failure."""
    _wait_for_resume_upload(page)
    _check_required_certify_boxes(page)
    _force_placeholder_selects(page, profile)
    # Re-fill empty required / aria-invalid text fields first
    try:
        bad = page.locator(
            "input[aria-invalid='true']:visible, textarea[aria-invalid='true']:visible, "
            "input:invalid:visible, textarea:invalid:visible, "
            "input[required]:visible, textarea[required]:visible"
        )
        for i in range(min(bad.count(), 40)):
            el = bad.nth(i)
            try:
                itype = (el.get_attribute("type", timeout=300) or "text").lower()
                if itype in ("hidden", "submit", "button", "file", "checkbox", "radio", "reset", "image"):
                    continue
                val = ""
                try:
                    val = el.input_value(timeout=300)
                except Exception:
                    pass
                if val and val.strip() and (el.get_attribute("aria-invalid", timeout=200) or "").lower() != "true":
                    continue
                hint = _get_field_hint(page, el)
                if not hint:
                    continue
                is_num = itype == "number" or (el.get_attribute("inputmode", timeout=200) == "numeric")
                ans = answer_text_question(
                    hint,
                    profile,
                    job.company,
                    job.role_title,
                    numeric_only=is_num,
                )
                el.fill(ans, timeout=1500)
            except Exception:
                continue
    except Exception:
        pass
    _fill_generic_fields(page, job, profile, resume_pdf)
    _force_placeholder_selects(page, profile)
    _check_required_certify_boxes(page)
    _wait_for_resume_upload(page)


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
    import re as _re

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

    for _pass in range(2):
        progressed = False
        cbs = page.locator("[role='combobox']:visible")
        for i in range(cbs.count()):
            cb = cbs.nth(i)
            try:
                already = cb.evaluate("""el => {
                    let cur = el.parentElement;
                    for (let k = 0; k < 5 && cur; k++, cur = cur.parentElement) {
                        const sv = cur.querySelector('[class*="singleValue"], [class*="single-value"], [class*="multi-value"]');
                        if (sv && sv.innerText && sv.innerText.trim()) return true;
                    }
                    return false;
                }""")
                if already:
                    continue
            except Exception:
                pass
            try:
                hint = _get_field_hint(page, cb)
                hl = hint.lower()
                search_prefix = ""
                if _re.search(r"\bcountry\b", hl) and not any(x in hl for x in ("sponsor", "visa", "authorized", "located", "legally")):
                    search_prefix = "India"
                elif (_re.search(r"\b(location|city)\b", hl) or "candidate-location" in hl) and "relocat" not in hl:
                    search_prefix = "Bengaluru"
                elif "school" in hl or "university" in hl:
                    search_prefix = "Indian Institute of Technology Madras"
                elif "degree" in hl:
                    search_prefix = "Bachelor"
                elif "discipline" in hl or "major" in hl:
                    search_prefix = "Data Science"

                cb.scroll_into_view_if_needed(timeout=1500)
                cb.click(timeout=1500)
                page.wait_for_timeout(250)

                opts_loc = page.locator("[role='option']:visible, .select__option:visible, [id*='-option-']:visible")
                # Only type search_prefix when dropdown is large (>15 options) or async (0 options before typing)
                if search_prefix and (opts_loc.count() == 0 or opts_loc.count() > 15):
                    cb.press_sequentially(search_prefix, delay=35)
                    page.wait_for_timeout(1200)
                    opts_loc = page.locator("[role='option']:visible, .select__option:visible, [id*='-option-']:visible")

                if opts_loc.count() > 0:
                    opts = [opts_loc.nth(k).inner_text(timeout=500).strip() for k in range(min(opts_loc.count(), 15))]
                    idx = choose_option(hint, opts, profile)
                    opts_loc.nth(idx).click(timeout=1500)
                    progressed = True
                    page.wait_for_timeout(250)
                    if page.locator("[role='listbox']:visible").count() > 0:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(100)
                else:
                    page.keyboard.press("Escape")
            except Exception:
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
        if not progressed:
            break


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


def _fill_text_inputs(page: Page, job: JobTarget, profile: CandidateProfile) -> None:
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


def _fill_generic_fields(page: Page, job: JobTarget, profile: CandidateProfile, resume_pdf: Optional[Path]) -> None:
    """Fill file upload, text/number/textarea inputs, selects, comboboxes, radios, and checkboxes."""
    if resume_pdf and resume_pdf.exists():
        file_inputs = page.locator("input[type='file']")
        count = file_inputs.count()
        targets: List[Locator] = []
        for i in range(count):
            f_el = file_inputs.nth(i)
            try:
                f_hint = _get_field_hint(page, f_el).lower()
                if "cover" in f_hint or "autofill" in f_hint:
                    continue
                targets.append(f_el)
            except Exception:
                continue
        if not targets and count > 0:
            for i in range(count):
                f_el = file_inputs.nth(i)
                try:
                    if "cover" not in _get_field_hint(page, f_el).lower():
                        targets.append(f_el)
                except Exception:
                    continue
        uploaded_any = False
        for f_el in targets:
            try:
                f_el.set_input_files(str(resume_pdf), timeout=3000)
                uploaded_any = True
            except Exception:
                continue
        if uploaded_any:
            # Allow async resume parsers (Greenhouse/Ashby) to settle before filling fields
            page.wait_for_timeout(1500)
            _wait_for_resume_upload(page, timeout_ms=10000)

    _fill_text_inputs(page, job, profile)

    selects = page.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            hint = _get_field_hint(page, sel)
            opts = sel.locator("option").all_inner_texts()
            if len(opts) <= 1:
                continue
            chosen_idx = choose_option(hint, opts, profile)
            if chosen_idx == 0 and opts[0].strip().lower() in PLACEHOLDER_SELECT_VALUES:
                chosen_idx = 1 if len(opts) > 1 else 0
            if 0 <= chosen_idx < len(opts) and opts[chosen_idx].strip().lower() in PLACEHOLDER_SELECT_VALUES:
                chosen_idx = next(
                    (j for j, o in enumerate(opts) if o.strip().lower() not in PLACEHOLDER_SELECT_VALUES),
                    chosen_idx,
                )
            sel.select_option(index=chosen_idx, timeout=1500)
        except Exception:
            continue

    _fill_comboboxes(page, profile)
    _fill_radiogroups(page, profile)
    _fill_text_inputs(page, job, profile)
    _force_placeholder_selects(page, profile)
    _check_required_certify_boxes(page)

    checkboxes = page.locator("input[type='checkbox']:visible")
    for i in range(checkboxes.count()):
        cb = checkboxes.nth(i)
        try:
            hint = _get_field_hint(page, cb).lower()
            if "follow" in hint and cb.is_checked(timeout=500):
                cb.uncheck(timeout=1500)
                continue
            if not cb.is_checked(timeout=500):
                if (
                    any(
                        k in hint
                        for k in (
                            "agree",
                            "consent",
                            "privacy",
                            "acknowledge",
                            "terms",
                            "certify",
                            "hereby",
                            "not knowingly withheld",
                            "notetaker",
                            "process",
                        )
                    )
                    or cb.get_attribute("required", timeout=500) is not None
                    or cb.get_attribute("aria-required", timeout=500) == "true"
                ):
                    cb.check(force=True, timeout=1500)
        except Exception:
            continue


def _click_submit(page: Page) -> bool:
    _wait_for_resume_upload(page, timeout_ms=8000)
    for sel in (
        "#submit_app:visible",
        "#btn-submit:visible",
        "button[data-testid='submit-application']:visible",
        "button[aria-label*='Submit application' i]:visible",
        "button[type='submit']:visible",
        "input[type='submit']:visible",
        "button:has-text('Submit application'):visible",
        "button:has-text('Submit Application'):visible",
        "button:has-text('SUBMIT APPLICATION'):visible",
        "button:has-text('Submit your application'):visible",
        "a:has-text('Submit application'):visible",
        "button:has-text('Submit'):visible",
        "button:has-text('Apply'):visible",
    ):
        loc = page.locator(sel)
        if loc.count() > 0:
            try:
                btn = loc.first
                btn.scroll_into_view_if_needed(timeout=2000)
                # Disabled while resume still parsing — wait briefly then retry click
                for _ in range(6):
                    disabled = False
                    try:
                        disabled = bool(
                            btn.get_attribute("disabled", timeout=200) is not None
                            or btn.get_attribute("aria-disabled", timeout=200) == "true"
                        )
                    except Exception:
                        disabled = False
                    if not disabled:
                        break
                    page.wait_for_timeout(700)
                btn.click(timeout=3000, force=True)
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

    easy_btn = page.locator("button[aria-label*='Easy Apply']:visible, button.jobs-apply-button:visible, button:has-text('Easy Apply'):visible")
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

    modal_sel = "dialog[open], [data-testid='dialog'][open], .jobs-easy-apply-modal:visible, [role='dialog']:visible"
    easy_btn.first.click(timeout=5000)
    try:
        page.wait_for_selector(modal_sel, timeout=6000)
    except Exception:
        try:
            easy_btn.first.click(timeout=2500)
            page.wait_for_selector(modal_sel, timeout=4000)
        except Exception:
            pass
    try:
        page.wait_for_selector(
            "dialog[open] button:has-text('Next'), dialog[open] button:has-text('Review'), "
            "dialog[open] button:has-text('Submit'), dialog[open] input, "
            "[role='dialog'] button:has-text('Next'), [role='dialog'] button:has-text('Submit')",
            timeout=6000,
        )
    except Exception:
        page.wait_for_timeout(1500)

    dlg_txt = ""
    dlg = page.locator(modal_sel)
    if dlg.count() > 0:
        try:
            dlg_txt = dlg.first.inner_text(timeout=800).lower()
        except Exception:
            pass
    if (
        ("sign in" in dlg_txt and ("join now" in dlg_txt or "join linkedin" in dlg_txt or "continue with google" in dlg_txt))
        or "sign in to apply" in dlg_txt
    ):
        return ApplicationResult(
            job_id=job.job_id,
            company=job.company,
            role_title=job.role_title,
            apply_url=job.apply_url,
            ats_type="linkedin",
            status="NEEDS_AUTH",
            resume_used=resume_str,
            error="LinkedIn Easy Apply prompted Sign in modal; re-run --linkedin-login.",
        )

    for _step in range(12):
        _fill_generic_fields(page, job, profile, resume_pdf)
        _force_placeholder_selects(page, profile)
        _check_required_certify_boxes(page)
        scope = dlg.first if dlg.count() > 0 else page

        submit_btn = scope.locator(
            "button[aria-label*='Submit application']:visible, "
            "button:has-text('Submit application'):visible, "
            "button:has-text('Submit'):visible"
        )
        if submit_btn.count() > 0:
            submit_btn.first.click(timeout=4000)
            page.wait_for_timeout(2500)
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
            # Validation after final submit — recover and retry once more
            err_txt = _collect_validation_errors(page)
            if err_txt or page.locator(".artdeco-inline-feedback--error:visible").count() > 0:
                _refill_after_validation(page, job, profile, resume_pdf)
                if submit_btn.count() > 0:
                    try:
                        submit_btn.first.click(timeout=4000)
                        page.wait_for_timeout(3000)
                    except Exception:
                        pass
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
                err_txt = _collect_validation_errors(page) or err_txt
                return ApplicationResult(
                    job_id=job.job_id,
                    company=job.company,
                    role_title=job.role_title,
                    apply_url=job.apply_url,
                    ats_type="linkedin",
                    status="FORM_INCOMPLETE",
                    resume_used=resume_str,
                    error=f"LinkedIn validation error after submit: {err_txt}"[:240],
                )

        next_btn = scope.locator(
            "button[aria-label*='Continue to next step']:visible, "
            "button[aria-label*='Review your application']:visible, "
            "button:has-text('Review'):visible, "
            "button:has-text('Next'):visible, "
            "button:has-text('Continue'):visible"
        )
        if next_btn.count() == 0:
            break
        next_btn.first.click(timeout=4000)
        page.wait_for_timeout(1200)

        err_loc = scope.locator(".artdeco-inline-feedback--error:visible, [role='alert']:visible")
        if err_loc.count() > 0 or _collect_validation_errors(page):
            # Recover: refill invalid fields and retry Next up to 2 times
            recovered = False
            for _retry in range(2):
                _refill_after_validation(page, job, profile, resume_pdf)
                page.wait_for_timeout(400)
                if next_btn.count() == 0:
                    break
                try:
                    next_btn.first.click(timeout=4000)
                    page.wait_for_timeout(1200)
                except Exception:
                    break
                still_err = scope.locator(".artdeco-inline-feedback--error:visible, [role='alert']:visible")
                if still_err.count() == 0 and not _collect_validation_errors(page):
                    recovered = True
                    break
            if not recovered and (err_loc.count() > 0 or _collect_validation_errors(page)):
                err_txt = _collect_validation_errors(page)
                if not err_txt:
                    try:
                        err_txt = " | ".join(err_loc.all_inner_texts())[:180]
                    except Exception:
                        err_txt = "validation failed"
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

    # Final sweep: maybe Review/Submit became available after last recovery
    _refill_after_validation(page, job, profile, resume_pdf)
    scope = dlg.first if dlg.count() > 0 else page
    for sel in (
        "button[aria-label*='Submit application']:visible",
        "button:has-text('Submit application'):visible",
        "button:has-text('Submit'):visible",
        "button:has-text('Review'):visible",
        "button:has-text('Next'):visible",
    ):
        loc = scope.locator(sel)
        if loc.count() == 0:
            continue
        try:
            loc.first.click(timeout=3000)
            page.wait_for_timeout(2500)
        except Exception:
            continue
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

    err_detail = _collect_validation_errors(page)
    return ApplicationResult(
        job_id=job.job_id,
        company=job.company,
        role_title=job.role_title,
        apply_url=job.apply_url,
        ats_type="linkedin",
        status="FORM_INCOMPLETE",
        resume_used=resume_str,
        error=(
            f"LinkedIn Easy Apply modal did not reach confirmation."
            + (f" Validation: {err_detail}" if err_detail else "")
        )[:240],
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
            use_chrome_profile = (
                job.ats_type == "linkedin"
                and CHROME_PROFILE_DIR.exists()
                and chrome_profile_has_li_at(CHROME_PROFILE_DIR)
            )
            if use_chrome_profile:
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
                    browser = p.chromium.launch(channel="chrome", headless=headless, args=launch_args)
                except Exception:
                    browser = p.chromium.launch(headless=headless, args=launch_args)
                ctx_kwargs: Dict[str, Any] = {
                    "viewport": {"width": 1280, "height": 900},
                    "user_agent": CLEAN_USER_AGENT,
                }
                if job.ats_type == "linkedin" and LINKEDIN_STATE_PATH.exists():
                    ctx_kwargs["storage_state"] = str(LINKEDIN_STATE_PATH)
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()
            apply_stealth(context)

            page.set_default_timeout(timeout_ms)
            wait_mode = "commit" if job.ats_type == "lever" else "domcontentloaded"
            # Career shells (Coinbase/Stripe/Dropbox/…) → Greenhouse embed before first paint.
            navigate_url = job.apply_url
            if job.ats_type != "linkedin":
                resolved = resolve_greenhouse_apply_url(job.apply_url, company=job.company)
                if resolved and resolved != job.apply_url:
                    navigate_url = resolved
                    job.ats_type = "greenhouse"
            page.goto(navigate_url, wait_until=wait_mode, timeout=max(timeout_ms, 20000))
            try:
                page.wait_for_selector(
                    "input, textarea, select, button[type='submit'], #submit_app, #btn-submit, iframe[src*='greenhouse.io/embed'], button.jobs-apply-button",
                    timeout=8000,
                )
            except Exception:
                pass
            page.wait_for_timeout(800)

            # Embedded Greenhouse forms (e.g. Databricks): follow iframe src directly
            if (
                job.ats_type != "linkedin"
                and page.locator("input[type='file'], input[type='email'], input[name*='email' i], input[name*='name' i]").count() == 0
            ):
                gh_iframe = page.locator("iframe[src*='greenhouse.io/embed'], iframe[src*='boards.greenhouse.io']")
                if gh_iframe.count() > 0:
                    iframe_src = gh_iframe.first.get_attribute("src")
                    if iframe_src:
                        page.goto(iframe_src, wait_until="domcontentloaded", timeout=max(timeout_ms, 15000))
                        try:
                            page.wait_for_selector("input, textarea, button[type='submit'], #submit_app", timeout=7000)
                        except Exception:
                            pass
                        page.wait_for_timeout(600)
                else:
                    # Shell still empty after initial resolve: retry gh_jid embed from live URL.
                    live_url = page.url or job.apply_url
                    retry_embed = resolve_greenhouse_apply_url(live_url, company=job.company)
                    if retry_embed and retry_embed not in (live_url, navigate_url):
                        page.goto(retry_embed, wait_until="domcontentloaded", timeout=max(timeout_ms, 15000))
                        try:
                            page.wait_for_selector("input, textarea, button[type='submit'], #submit_app", timeout=7000)
                        except Exception:
                            pass
                        page.wait_for_timeout(600)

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
                apply_btn = page.locator(
                    "a:has-text('Apply for this job'):visible, button:has-text('Apply for this job'):visible, "
                    "a:has-text('Apply now'):visible, button:has-text('Apply now'):visible, "
                    "a:has-text('Apply'):visible, button:has-text('Apply'):visible"
                )
                if apply_btn.count() > 0:
                    try:
                        apply_btn.first.click(timeout=3000)
                        page.wait_for_timeout(2000)
                    except Exception:
                        pass
                gh_iframe = page.locator("iframe[src*='greenhouse.io/embed'], iframe[src*='boards.greenhouse.io']")
                if page.locator("input[type='file'], input[type='email'], input[name*='email' i]").count() == 0 and gh_iframe.count() > 0:
                    iframe_src = gh_iframe.first.get_attribute("src")
                    if iframe_src:
                        page.goto(iframe_src, wait_until="domcontentloaded", timeout=max(timeout_ms, 15000))
                        try:
                            page.wait_for_selector("input, textarea, button[type='submit'], #submit_app", timeout=7000)
                        except Exception:
                            pass

            attempt_started_at = time.time()
            _fill_generic_fields(page, job, profile, resume_pdf)
            _force_placeholder_selects(page, profile)
            _check_required_certify_boxes(page)
            _wait_for_resume_upload(page)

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

            confirmation = None
            err_detail = ""
            submitted = False
            for attempt in range(3):
                if attempt > 0:
                    _refill_after_validation(page, job, profile, resume_pdf)
                submitted = _click_submit(page)
                if not submitted:
                    # Some career sites (Coinbase/Stripe/Dropbox shells) hide GH submit until Apply is clicked
                    apply_btn = page.locator(
                        "a:has-text('Apply for this job'):visible, button:has-text('Apply for this job'):visible, "
                        "a:has-text('Apply now'):visible, button:has-text('Apply now'):visible, "
                        "a:has-text('Submit application'):visible, button:has-text('Apply'):visible"
                    )
                    if apply_btn.count() > 0:
                        try:
                            apply_btn.first.click(timeout=3000)
                            page.wait_for_timeout(2000)
                            submitted = _click_submit(page)
                        except Exception:
                            pass
                if not submitted:
                    continue

                page.wait_for_timeout(3500)
                if _page_needs_email_verification(page):
                    break  # handled below
                if _page_has_blocking_captcha(page):
                    break
                if _page_says_already_applied(page):
                    context.close()
                    if browser:
                        browser.close()
                    return ApplicationResult(
                        job_id=job.job_id,
                        company=job.company,
                        role_title=job.role_title,
                        apply_url=job.apply_url,
                        ats_type=job.ats_type,
                        status="ALREADY_APPLIED",
                        resume_used=resume_str,
                    )
                confirmation = _extract_confirmation(page)
                if confirmation:
                    break
                err_detail = _collect_validation_errors(page)
                # No errors and still no confirmation — give SPA one more beat once
                if not err_detail and attempt == 0:
                    page.wait_for_timeout(2500)
                    confirmation = _extract_confirmation(page)
                    if confirmation:
                        break
                if not err_detail and attempt >= 1:
                    # Stop thrashing when submit appears to have left the form without a banner
                    break

            if not submitted and not _page_needs_email_verification(page):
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

            if _page_needs_email_verification(page):
                code, otp_status = fetch_greenhouse_security_code(
                    job.company,
                    since_epoch=attempt_started_at,
                )
                if not code or not _fill_greenhouse_security_code(page, code):
                    context.close()
                    if browser:
                        browser.close()
                    msg = (
                        "Greenhouse emailed an 8-char verification code; set GMAIL_APP_PASSWORD in ~/.hermes/.env for background auto-completion."
                        if otp_status == "no_email_reader_configured"
                        else f"Greenhouse email verification code unavailable ({otp_status})."
                    )
                    return ApplicationResult(
                        job_id=job.job_id,
                        company=job.company,
                        role_title=job.role_title,
                        apply_url=job.apply_url,
                        ats_type=job.ats_type,
                        status="NEEDS_EMAIL_OTP",
                        resume_used=resume_str,
                        error=msg,
                    )

                if not _click_submit(page):
                    context.close()
                    if browser:
                        browser.close()
                    return ApplicationResult(
                        job_id=job.job_id,
                        company=job.company,
                        role_title=job.role_title,
                        apply_url=job.apply_url,
                        ats_type=job.ats_type,
                        status="FAILED",
                        resume_used=resume_str,
                        error="Submit button not found after entering Greenhouse security code.",
                    )
                page.wait_for_timeout(4500)
                if _page_needs_email_verification(page):
                    context.close()
                    if browser:
                        browser.close()
                    return ApplicationResult(
                        job_id=job.job_id,
                        company=job.company,
                        role_title=job.role_title,
                        apply_url=job.apply_url,
                        ats_type=job.ats_type,
                        status="NEEDS_EMAIL_OTP",
                        resume_used=resume_str,
                        error="Submitted Greenhouse security code was rejected or expired.",
                    )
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
                        error="Interactive CAPTCHA triggered after security code.",
                    )
                confirmation = _extract_confirmation(page)
            elif _page_has_blocking_captcha(page):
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

            if not confirmation:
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

            if not err_detail:
                err_detail = _collect_validation_errors(page)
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
                error=f"Submit clicked but no confirmation message detected.{f' Validation: {err_detail}' if err_detail else ''}",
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
