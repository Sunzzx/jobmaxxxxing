---
name: jobmaxxxxing
description: Real-time autonomous ATS job application engine (Greenhouse, Lever, Ashby, LinkedIn, Generic) with Playwright form submission, PDF resume upload, and screenshot-verified receipts.
---

# jobmaxxxxing

Use this skill to run or manage the consolidated real-time job application pipeline.

## Commands
- **Apply now:** `/Users/ayu/.hermes/hermes-agent/.venv/bin/python3 /Users/ayu/.hermes/scripts/jobmaxxxxing_cron.py`
- **Dry-run:** `PYTHONPATH=/Users/ayu/Developer/jobmaxxxxing /Users/ayu/.hermes/hermes-agent/.venv/bin/python3 -m jobmaxxxxing.cli --dry-run`
- **Save LinkedIn session (one-time):** `PYTHONPATH=/Users/ayu/Developer/jobmaxxxxing /Users/ayu/.hermes/hermes-agent/.venv/bin/python3 -m jobmaxxxxing.cli --linkedin-login`

## Strict Invariant
Only applications that produce a verified post-submit confirmation page and screenshot receipt in `~/.hermes/state/receipts/` are recorded as `APPLIED` in `~/.hermes/state/APPLICATIONS_LEDGER.json`.
