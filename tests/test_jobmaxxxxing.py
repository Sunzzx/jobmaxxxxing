"""Unit & Playwright end-to-end form-submission tests for jobmaxxxxing."""

from __future__ import annotations

import http.server
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

from jobmaxxxxing.applicator import apply_to_job
from jobmaxxxxing.profile import CandidateProfile, select_resume_pdf
from jobmaxxxxing.solver import answer_text_question, choose_option
from jobmaxxxxing.sources import (
    CHROME_PERSISTENT_IGNORE_ARGS,
    JobTarget,
    detect_ats_type,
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

    def test_role_filtering(self):
        self.assertTrue(matches_target_role("Machine Learning Engineer"))
        self.assertTrue(matches_target_role("Quantitative Researcher - Alpha"))
        self.assertFalse(matches_target_role("Account Executive, AI Native"))
        self.assertFalse(matches_target_role("Accounting Analytics & BI Engineer"))

    def test_solver_fields_and_eeo(self):
        p = CandidateProfile()
        self.assertEqual(answer_text_question("First Name", p), "Ayush")
        self.assertEqual(answer_text_question("Email Address", p), p.email)
        self.assertEqual(answer_text_question("Start date year", p, numeric_only=True), "2023")
        self.assertEqual(answer_text_question("End date year", p, numeric_only=True), "2027")
        self.assertEqual(choose_option("Country", ["United States +1", "British Indian Ocean Territory +246", "India +91"], p), 2)
        self.assertEqual(choose_option("Gender", ["Male", "Female", "Decline to self-identify"], p), 2)
        self.assertEqual(choose_option("Are you legally authorized to work?", ["Select", "Yes", "No"], p), 1)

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


if __name__ == "__main__":
    unittest.main()
