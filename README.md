# jobmaxxxxing

Real-time autonomous ATS job application engine and Hermes skill.

## What It Does
1. **Live ATS Discovery (`sources.py`):** Pulls direct application URLs from Greenhouse, Lever, Ashby, and RemoteOK APIs.
2. **Resume & Profile Matching (`profile.py`):** Selects the best PDF resume from `~/.hermes/resumes/RESUME_INDEX.json` and loads candidate data from `~/.hermes/state/USER_BRAIN.json`.
3. **Screening & Assessment Solver (`solver.py`):** Answers structured form fields, EEO/work-auth dropdowns, MCQs, and open-ended prompts using **Hermes Gateway AI** (`http://127.0.0.1:8642/v1/chat/completions` with `API_SERVER_KEY`) plus deterministic rules.
4. **Verified Playwright Submission (`applicator.py`):** Opens the live ATS form in headless Chromium, uploads the PDF resume, fills visible fields, clicks Submit, and **only** records `"APPLIED"` when a real confirmation message appears (saving screenshot proof to `~/.hermes/state/receipts/`). Stops cleanly on CAPTCHA or missing auth without faking submissions.

## Usage
```bash
# Dry-run: list live ATS targets
python3 -m jobmaxxxxing.cli --dry-run

# Apply to up to 5 real jobs
python3 -m jobmaxxxxing.cli --max-apply 5

# Optional: save LinkedIn session for Easy Apply jobs
python3 -m jobmaxxxxing.cli --linkedin-login
```
