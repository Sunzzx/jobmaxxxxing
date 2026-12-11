"""Unit & Playwright end-to-end form-submission tests for jobmaxxxxing."""

from __future__ import annotations

import http.server
import io
import socketserver
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from jobmaxxxxing.applicator import apply_to_job
from jobmaxxxxing.cli import _run_jobmaxxxxing_locked, _should_skip_seen
from jobmaxxxxing.profile import CandidateProfile, select_resume_pdf
from jobmaxxxxing.solver import _is_error_response, answer_text_question, choose_option
from jobmaxxxxing.sources import (
    CHROME_PERSISTENT_IGNORE_ARGS,
    JobTarget,
    detect_ats_type,
    discover_live_jobs,
    fetch_internet_wide_jobs,
    is_chrome_profile_locked,
    matches_target_role,
)

MOCK_ATS_HTML = """<!doctype html>
<html><body>
  <h1>Apply for ML Engineer</h1>
  <form id="appForm" onsubmit="event.preventDefault(); document.body.innerHTML='<h2>Thank you for applying! We have received your application.</h2>';">
    <label for="first_name">First Name</label>
    <input id="first_name" name="first_name" type="text" required />
    <label for="last_name">Last Name</label>
    <input id="last_name" name="last_name" type="text" required />
    <label for="email">Email</label>
    <input id="email" name="email" type="email" required />
    <label for="phone">Phone</label>
    <input id="phone" name="phone" type="tel" required />
    <label for="github">GitHub URL</label>
    <input id="github" name="github" type="text" />
    <label for="resume">Resume</label>
    <input id="resume" name="resume" type="file" required />
    <label for="auth">Are you authorized to work?</label>
    <select id="auth" name="auth">
      <option value="">Select...</option>
      <option value="yes">Yes</option>
      <option value="no">No</option>
    </select>
    <label for="agree"><input id="agree" type="checkbox" required /> I agree to the privacy policy</label>
    <button type="submit">Submit Application</button>
  </form>
</body></html>
"""


class TestJobmaxxxxing(unittest.TestCase):
    def test_detect_ats_type(self):
        self.assertEqual(detect_ats_type("https://boards.greenhouse.io/anthropic/jobs/123"), "greenhouse")
        self.assertEqual(detect_ats_type("https://jobs.lever.co/mistral/abc"), "lever")
        self.assertEqual(detect_ats_type("https://jobs.ashbyhq.com/openai/xyz"), "ashby")
        self.assertEqual(detect_ats_type("https://www.linkedin.com/jobs/view/123"), "linkedin")
        self.assertEqual(detect_ats_type("https://www.coinbase.com/careers/positions/1?gh_jid=8175569"), "greenhouse")

    def test_resolve_greenhouse_career_shell_gh_jid(self):
        from jobmaxxxxing.sources import (
            extract_gh_jid,
            greenhouse_embed_url,
            infer_greenhouse_board,
            resolve_greenhouse_apply_url,
        )

        shell = "https://www.coinbase.com/careers/positions/8175569?gh_jid=8175569"
        self.assertEqual(extract_gh_jid(shell), "8175569")
        self.assertEqual(extract_gh_jid("https://jobs.dropbox.com/listing/7758123"), "7758123")
        self.assertEqual(infer_greenhouse_board(shell, company="coinbase"), "coinbase")
        self.assertEqual(infer_greenhouse_board("https://stripe.com/jobs/search?gh_jid=8301379", ""), "stripe")
        self.assertEqual(infer_greenhouse_board("https://careers.datadoghq.com/detail/8181440/?gh_jid=8181440", ""), "datadog")
        self.assertEqual(
            resolve_greenhouse_apply_url(shell, company="coinbase"),
            greenhouse_embed_url("coinbase", "8175569"),
        )
        self.assertEqual(
            resolve_greenhouse_apply_url("https://stripe.com/jobs/search?gh_jid=8301379", company="stripe"),
            "https://job-boards.greenhouse.io/embed/job_app?for=stripe&token=8301379",
        )
        # Already-embed URLs stay put.
        embed = "https://job-boards.greenhouse.io/embed/job_app?for=dropbox&token=1"
        self.assertEqual(resolve_greenhouse_apply_url(embed, "dropbox"), embed)
        # Lever untouched.
        lever = "https://jobs.lever.co/spotify/abc/apply"
        self.assertEqual(resolve_greenhouse_apply_url(lever, "spotify"), lever)

    def test_role_filtering(self):
        self.assertTrue(matches_target_role("Machine Learning Engineer"))
        self.assertTrue(matches_target_role("Quantitative Researcher - Alpha"))
        self.assertFalse(matches_target_role("Account Executive, AI Native"))
        self.assertFalse(matches_target_role("Accounting Analytics & BI Engineer"))

    def test_internet_wide_feeds_parse_and_deduplicate_targets(self):
        responses = {
            "https://himalayas.app/jobs/api?limit=50": {
                "jobs": [
                    {
                        "companyName": "Himalayas Co",
                        "title": "Machine Learning Engineer",
                        "applicationLink": "https://boards.greenhouse.io/himalayas/jobs/1",
                        "excerpt": "Build models",
                    }
                ]
            },
            "https://remotive.com/api/remote-jobs?category=software-dev&limit=50": {
                "jobs": [
                    {
                        "company_name": "Remotive Co",
                        "title": "Backend Engineer",
                        "url": "https://jobs.lever.co/remotive/2",
                        "description": "Build services",
                    }
                ]
            },
            "https://www.arbeitnow.com/api/job-board-api": {
                "data": [
                    {
                        "company_name": "Duplicate Co",
                        "title": "AI Engineer",
                        "url": "https://boards.greenhouse.io/himalayas/jobs/1",
                    },
                    {
                        "company_name": "Generic Co",
                        "title": "Software Engineer",
                        "url": "https://careers.example/apply/3",
                    },
                    {
                        "company_name": "Marketing Co",
                        "title": "Marketing Manager",
                        "url": "https://jobs.example/apply/3",
                    },
                ]
            },
        }
        with patch("jobmaxxxxing.sources._fetch_json", side_effect=lambda url: responses[url]):
            targets = fetch_internet_wide_jobs()

        self.assertEqual([target.source for target in targets], ["himalayas", "remotive"])
        self.assertEqual([target.apply_url for target in targets], [
            "https://boards.greenhouse.io/himalayas/jobs/1",
            "https://jobs.lever.co/remotive/2",
        ])
        self.assertEqual(targets[0].description, "Build models")

    def test_discovery_includes_each_supported_source(self):
        def target(source):
            return JobTarget(source, source, "ML Engineer", f"https://{source}.example/job", "generic", source)

        with (
            patch("jobmaxxxxing.sources.fetch_greenhouse_jobs", return_value=[target("greenhouse")]),
            patch("jobmaxxxxing.sources.fetch_ashby_jobs", return_value=[target("ashby")]),
            patch("jobmaxxxxing.sources.fetch_lever_jobs", return_value=[target("lever")]),
            patch("jobmaxxxxing.sources.fetch_remoteok_ats_jobs", return_value=[target("remoteok_ats")]),
            patch("jobmaxxxxing.sources.fetch_internet_wide_jobs", return_value=[target("internet_wide")]),
            patch("jobmaxxxxing.sources.fetch_linkedin_easy_apply_jobs") as linkedin,
        ):
            targets = discover_live_jobs(seen_ids=set(), max_results=5, include_linkedin=False)

        self.assertEqual([target.source for target in targets], [
            "greenhouse", "ashby", "lever", "remoteok_ats", "internet_wide",
        ])
        linkedin.assert_not_called()

    def test_linkedin_is_skipped_when_profile_has_no_cookie(self):
        linkedin_job = JobTarget(
            "linkedin-1", "LinkedIn Co", "ML Engineer",
            "https://www.linkedin.com/jobs/view/1", "linkedin", "test",
        )
        greenhouse_job = JobTarget(
            "greenhouse-1", "Greenhouse Co", "AI Engineer",
            "https://boards.greenhouse.io/example/jobs/1", "greenhouse", "test",
        )
        output = io.StringIO()
        with (
            patch("jobmaxxxxing.cli.CandidateProfile.load", return_value=CandidateProfile()),
            patch("jobmaxxxxing.cli._load_list", return_value=[]),
            patch("jobmaxxxxing.cli.chrome_profile_has_li_at", return_value=False),
            patch("jobmaxxxxing.cli.discover_live_jobs", return_value=[linkedin_job, greenhouse_job]) as discover,
            redirect_stdout(output),
        ):
            result = _run_jobmaxxxxing_locked(dry_run=True)

        self.assertEqual(result, 0)
        discover.assert_called_once_with(seen_ids=set(), max_results=160, include_linkedin=False)
        self.assertIn("LinkedIn skipped", output.getvalue())
        self.assertIn("GREENHOUSE", output.getvalue())
        self.assertNotIn("LINKEDIN", output.getvalue())

    def test_solver_fields_and_eeo(self):
        p = CandidateProfile()
        self.assertEqual(answer_text_question("First Name", p), "Ayush")
        self.assertEqual(answer_text_question("Email Address", p), p.email)
        self.assertEqual(answer_text_question("Start date year", p, numeric_only=True), "2023")
        self.assertEqual(answer_text_question("End date year", p, numeric_only=True), "2027")
        self.assertEqual(choose_option("Country", ["United States +1", "British Indian Ocean Territory +246", "India +91"], p), 2)
        self.assertEqual(choose_option("Gender", ["Male", "Female", "Decline to self-identify"], p), 2)
        self.assertEqual(choose_option("Are you legally authorized to work?", ["Select", "Yes", "No"], p), 1)
        self.assertEqual(answer_text_question("Name _systemfield_name", p), p.full_name)
        self.assertEqual(answer_text_question("X Profile", p), "https://x.com/its_ayu5")
        self.assertTrue(_is_error_response("Model 'gemini-3.8-flash' isn't available on Google Antigravity"))
        self.assertFalse(_is_error_response("Immediate — no corporate notice clock."))

    def test_seen_retry_policy(self):
        import datetime
        now = datetime.datetime.now().astimezone()
        self.assertTrue(_should_skip_seen({"status": "APPLIED", "checked_at": now.isoformat()}, now))
        self.assertFalse(_should_skip_seen({"status": "NEEDS_AUTH", "checked_at": now.isoformat()}, now))
        old = (now - datetime.timedelta(hours=13)).isoformat()
        self.assertFalse(_should_skip_seen({"status": "FORM_INCOMPLETE", "checked_at": old}, now))
        self.assertTrue(_should_skip_seen({"status": "FORM_INCOMPLETE", "checked_at": now.isoformat()}, now))

    def test_ashby_multi_file_upload_and_iframe_embed(self):
        ashby_html = """<!doctype html><html><body>
          <form onsubmit="event.preventDefault(); if(document.getElementById('_systemfield_resume').files.length===1 && document.getElementById('_systemfield_name').value==='Ayush Kandwal'){document.body.innerHTML='<h2>Thank you for applying!</h2>';}">
            <label for="autofill">Autofill from resume</label>
            <input id="autofill" type="file" />
            <label for="_systemfield_name">Name</label>
            <input id="_systemfield_name" name="_systemfield_name" type="text" required />
            <label for="_systemfield_email">Email</label>
            <input id="_systemfield_email" name="_systemfield_email" type="email" required />
            <label for="_systemfield_resume">Resume</label>
            <input id="_systemfield_resume" name="_systemfield_resume" type="file" required />
            <button type="submit">Submit Application</button>
          </form></body></html>"""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "ashby.html").write_text(ashby_html, encoding="utf-8")
            embed_html = f"""<!doctype html><html><body>
              <iframe src="https://boards.greenhouse.io/embed/job_app?x=1"></iframe>
              </body></html>"""
            class Handler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=tmp, **kwargs)
                def log_message(self, *args):
                    pass
            with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    job = JobTarget("t-ashby", "Supabase", "AI Engineer", f"http://127.0.0.1:{port}/ashby.html", "ashby", "test")
                    res = apply_to_job(job, CandidateProfile.load(), headless=True)
                    self.assertEqual(res.status, "APPLIED", msg=res.error)
                finally:
                    httpd.shutdown()

    def test_resume_selection(self):
        pdf = select_resume_pdf("Quantitative Researcher & ML Engineer", "pytorch python")
        self.assertIsNotNone(pdf)
        self.assertTrue(pdf.exists())

    def test_chrome_profile_lock_helper(self):
        import os

        self.assertIn("--use-mock-keychain", CHROME_PERSISTENT_IGNORE_ARGS)
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            self.assertFalse(is_chrome_profile_locked(pdir))
            lock = pdir / "SingletonLock"
            os.symlink(f"localhost-{os.getpid()}", lock)
            self.assertTrue(is_chrome_profile_locked(pdir))
            lock.unlink()
            os.symlink("localhost-99999999", lock)
            self.assertFalse(is_chrome_profile_locked(pdir))
            self.assertFalse(lock.is_symlink())

    def test_playwright_real_form_submission(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_file = Path(tmp) / "apply.html"
            html_file.write_text(MOCK_ATS_HTML, encoding="utf-8")

            class Handler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=tmp, **kwargs)
                def log_message(self, *args):
                    pass

            with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    job = JobTarget(
                        job_id="test-mock-ats-001",
                        company="TestCorp",
                        role_title="ML Engineer",
                        apply_url=f"http://127.0.0.1:{port}/apply.html",
                        ats_type="greenhouse",
                        source="test",
                    )
                    res = apply_to_job(job, CandidateProfile.load(), headless=True)
                    self.assertEqual(res.status, "APPLIED", msg=res.error)
                    self.assertIn("thank you for applying", res.confirmation_excerpt.lower())
                    self.assertTrue(Path(res.receipt_screenshot).exists())
                finally:
                    httpd.shutdown()

    def test_parse_greenhouse_security_code_and_cli_parser(self):
        from jobmaxxxxing.otp import _company_matches, _parse_gmail_cli_messages, parse_greenhouse_security_code

        sample_cli = """
--- Message 1 ---
Subject: Security code for your application to Cloudflare
From: Greenhouse <no-reply@us.greenhouse-mail.io>
Date: Tue, 01 Dec 2026 14:53:32 +0000
---
<p>Copy and paste this code into the security code field on your application:</p>
<h1>61009037</h1>
<p>After you enter the code, resubmit your application.</p>
"""
        msgs = _parse_gmail_cli_messages(sample_cli)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["subject"], "Security code for your application to Cloudflare")
        self.assertTrue(_company_matches("Cloudflare", msgs[0]["subject"], msgs[0]["body"]))
        self.assertFalse(_company_matches("Anthropic", msgs[0]["subject"], msgs[0]["body"]))
        self.assertEqual(parse_greenhouse_security_code(msgs[0]["body"]), "61009037")
        self.assertEqual(parse_greenhouse_security_code("<h1>AB12CD34</h1>"), "AB12CD34")

    def test_greenhouse_email_otp_auto_completion_and_missing_reader(self):
        from unittest.mock import patch

        otp_html = """<!doctype html><html><body>
          <form id="app-form" onsubmit="event.preventDefault(); handleSubmit();">
            <label for="first_name">First Name</label>
            <input id="first_name" type="text" required />
            <label for="email">Email</label>
            <input id="email" type="email" required />
            <div id="otp-box" style="display:none;">
              <p>Enter the 8-character code sent to your email:</p>
              <input id="security-input-0" maxlength="1" />
              <input id="security-input-1" maxlength="1" />
              <input id="security-input-2" maxlength="1" />
              <input id="security-input-3" maxlength="1" />
              <input id="security-input-4" maxlength="1" />
              <input id="security-input-5" maxlength="1" />
              <input id="security-input-6" maxlength="1" />
              <input id="security-input-7" maxlength="1" />
            </div>
            <button type="submit">Submit Application</button>
          </form>
          <script>
            let stage = 0;
            function handleSubmit() {
              if (stage === 0) {
                stage = 1;
                document.getElementById('otp-box').style.display = 'block';
                return;
              }
              let code = '';
              for (let i = 0; i < 8; i++) {
                code += document.getElementById('security-input-' + i).value;
              }
              if (code === '61009037') {
                document.body.innerHTML = '<h2>Thank you for applying!</h2>';
              }
            }
          </script>
        </body></html>"""

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "otp.html").write_text(otp_html, encoding="utf-8")

            class Handler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=tmp, **kwargs)
                def log_message(self, *args):
                    pass

            with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    job = JobTarget("t-otp-1", "Cloudflare", "AI Engineer", f"http://127.0.0.1:{port}/otp.html", "greenhouse", "test")
                    with patch("jobmaxxxxing.applicator.fetch_greenhouse_security_code", return_value=("61009037", "gmail_cli")):
                        res = apply_to_job(job, CandidateProfile.load(), headless=True)
                    self.assertEqual(res.status, "APPLIED", msg=res.error)

                    job2 = JobTarget("t-otp-2", "Cloudflare", "AI Engineer", f"http://127.0.0.1:{port}/otp.html", "greenhouse", "test")
                    with patch("jobmaxxxxing.applicator.fetch_greenhouse_security_code", return_value=(None, "no_email_reader_configured")):
                        res2 = apply_to_job(job2, CandidateProfile.load(), headless=True)
                    self.assertEqual(res2.status, "NEEDS_EMAIL_OTP", msg=res2.error)
                finally:
                    httpd.shutdown()

    def test_filter_and_prioritize_targets_dedup_and_new_companies(self):
        from jobmaxxxxing.cli import filter_and_prioritize_targets

        targets = [
            JobTarget("1", "Anthropic", "ML Engineer", "https://job-boards.greenhouse.io/anthropic/jobs/999", "greenhouse", "test"),
            JobTarget("2", "Anthropic", "Research Engineer", "https://job-boards.greenhouse.io/anthropic/jobs/888", "greenhouse", "test"),
            JobTarget("3", "NewCo", "AI Engineer", "https://boards.greenhouse.io/newco/jobs/1", "greenhouse", "test"),
            JobTarget("4", "NewCo", "Backend Engineer", "https://boards.greenhouse.io/newco/jobs/2", "greenhouse", "test"),
            JobTarget("5", "NewCo", "AI Engineer", "https://boards.greenhouse.io/newco/jobs/1?utm=abc", "greenhouse", "test"),
            JobTarget("6", "FreshCorp", "ML Systems Engineer", "https://jobs.ashbyhq.com/freshcorp/123", "ashby", "test"),
        ]
        ledger = [{"company": "Anthropic", "role_title": "ML Engineer", "apply_url": "https://job-boards.greenhouse.io/anthropic/jobs/111"}]
        ordered = filter_and_prioritize_targets(targets, ledger, [])
        ids = [t.job_id for t in ordered]
        self.assertNotIn("1", ids)  # duplicate (company, role) excluded
        self.assertNotIn("5", ids)  # duplicate URL/role in same batch excluded
        self.assertEqual(ids[:2], ["3", "6"])  # new companies spread 1st pass
        self.assertEqual(ids[2:], ["4", "2"])  # overflow new company, then known company

    def test_validation_retry_placeholder_select_and_certify(self):
        """Post-submit recovery fills stuck SELECT... and required certify checkbox."""
        html = """<!doctype html><html><body>
          <form id="f" onsubmit="return handleSubmit(event)">
            <label for="first_name">First Name</label>
            <input id="first_name" name="first_name" type="text" required />
            <label for="email">Email</label>
            <input id="email" name="email" type="email" required />
            <label for="loc">Location</label>
            <select id="loc" name="loc" required>
              <option value="">SELECT...</option>
              <option value="blr">Bengaluru, India</option>
              <option value="remote">Remote</option>
            </select>
            <label for="cert">
              <input id="cert" name="cert" type="checkbox" />
              I hereby certify that I have not knowingly withheld any information
            </label>
            <div id="err" role="alert" style="display:none;color:red"></div>
            <button type="submit">Submit Application</button>
          </form>
          <script>
            let stage = 0;
            function handleSubmit(e) {
              e.preventDefault();
              const loc = document.getElementById('loc');
              const cert = document.getElementById('cert');
              const err = document.getElementById('err');
              if (!loc.value || !cert.checked) {
                err.style.display = 'block';
                err.innerText = 'Your form needs corrections. Missing entry for required field: ' +
                  (!loc.value ? 'Location' : 'I hereby certify that I have not knowingly withheld');
                loc.setAttribute('aria-invalid', !loc.value ? 'true' : 'false');
                return false;
              }
              document.body.innerHTML = '<h2>Thank you for applying! We have received your application.</h2>';
              return false;
            }
          </script>
        </body></html>"""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "val.html").write_text(html, encoding="utf-8")

            class Handler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=tmp, **kwargs)

                def log_message(self, *args):
                    pass

            with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    job = JobTarget(
                        "t-val-retry",
                        "RetryCorp",
                        "ML Engineer",
                        f"http://127.0.0.1:{port}/val.html",
                        "greenhouse",
                        "test",
                    )
                    res = apply_to_job(job, CandidateProfile.load(), headless=True)
                    self.assertEqual(res.status, "APPLIED", msg=res.error)
                    self.assertIn("thank you for applying", res.confirmation_excerpt.lower())
                finally:
                    httpd.shutdown()

    def test_collect_validation_helpers_unit(self):
        from jobmaxxxxing.applicator import PLACEHOLDER_SELECT_VALUES, CONFIRMATION_PHRASES

        self.assertIn("select...", PLACEHOLDER_SELECT_VALUES)
        self.assertIn("we'll be in touch", CONFIRMATION_PHRASES)


if __name__ == "__main__":
    unittest.main()
