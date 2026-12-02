from __future__ import annotations

import email
from email.header import decode_header
from email.utils import parsedate_to_datetime
import imaplib
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Dict, List, Optional, Tuple


DEFAULT_HERMES_ENV = Path.home() / ".hermes" / ".env"
DEFAULT_GMAIL_CLI = Path.home() / ".gemini" / "antigravity" / "bin" / "gmail"


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def parse_greenhouse_security_code(text: str) -> Optional[str]:
    """Extract the 8-character Greenhouse security code from an email body."""
    if not text:
        return None

    h1_match = re.search(r"<h1[^>]*>\s*([A-Za-z0-9]{8})\s*</h1>", text, re.IGNORECASE)
    if h1_match:
        return h1_match.group(1)

    for line in text.splitlines():
        stripped = line.strip()
        if re.fullmatch(r"[A-Za-z0-9]{8}", stripped) and any(ch.isdigit() for ch in stripped):
            return stripped

    phrase_match = re.search(
        r"(?:security\s+code|paste\s+this\s+code)[^A-Za-z0-9]{0,120}\b([A-Za-z0-9]{8})\b",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if phrase_match and any(ch.isdigit() for ch in phrase_match.group(1)):
        return phrase_match.group(1)

    return None


def _load_env(env_path: Path = DEFAULT_HERMES_ENV) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            values[key] = val
    values.update(os.environ)
    return values


def _parse_date_epoch(date_str: str) -> Optional[float]:
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str.strip())
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=email.utils.localtime().tzinfo).timestamp()
        return dt.timestamp()
    except Exception:
        return None


def _company_matches(company: str, subject: str, body: str) -> bool:
    comp_norm = _norm(company)
    if not comp_norm:
        return True
    haystack = _norm(f"{subject} {body[:1000]}")
    if comp_norm in haystack:
        return True
    tokens = [t for t in re.split(r"[^a-z0-9]+", company.lower()) if len(t) >= 3]
    return any(t in haystack for t in tokens)


def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    parts: List[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="ignore"))
        else:
            parts.append(chunk)
    return "".join(parts)


def _extract_email_body(msg: email.message.Message) -> str:
    bodies: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            if ctype in ("text/html", "text/plain"):
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    bodies.append(payload.decode(charset, errors="ignore"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            bodies.append(payload.decode(charset, errors="ignore"))
    return "\n".join(bodies)


def _fetch_via_imap(
    company: str,
    since_epoch: float,
    email_addr: str,
    app_password: str,
) -> Tuple[Optional[str], str]:
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", timeout=15) as imap:
            imap.login(email_addr, app_password)
            imap.select("INBOX", readonly=True)
            status, data = imap.search(None, '(FROM "greenhouse")')
            if status != "OK" or not data or not data[0]:
                return None, "pending"
            msg_ids = data[0].split()[-15:]
            for msg_id in reversed(msg_ids):
                f_status, msg_data = imap.fetch(msg_id, "(RFC822)")
                if f_status != "OK" or not msg_data:
                    continue
                raw_bytes = None
                for item in msg_data:
                    if isinstance(item, tuple) and len(item) >= 2:
                        raw_bytes = item[1]
                        break
                if not raw_bytes:
                    continue
                msg = email.message_from_bytes(raw_bytes)
                msg_epoch = _parse_date_epoch(msg.get("Date", ""))
                if msg_epoch is not None and msg_epoch < (since_epoch - 90.0):
                    continue
                subject = _decode_mime_header(msg.get("Subject", ""))
                if "security code" not in subject.lower():
                    continue
                body = _extract_email_body(msg)
                if not _company_matches(company, subject, body):
                    continue
                code = parse_greenhouse_security_code(body)
                if code:
                    return code, "imap"
        return None, "pending"
    except Exception as exc:
        return None, f"imap_error:{exc}"


def _parse_gmail_cli_messages(output: str) -> List[Dict[str, str]]:
    blocks = re.split(r"(?m)^---\s*Message\s+\d+\s*---\s*$", output or "")
    messages: List[Dict[str, str]] = []
    for block in blocks[1:]:
        parts = re.split(r"(?m)^---\s*$", block, maxsplit=1)
        header_text = parts[0] if parts else ""
        body_text = parts[1] if len(parts) > 1 else ""
        headers: Dict[str, str] = {}
        for line in header_text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        messages.append(
            {
                "subject": headers.get("subject", ""),
                "from": headers.get("from", ""),
                "date": headers.get("date", ""),
                "body": body_text,
            }
        )
    return messages


def _find_gmail_cli() -> Optional[str]:
    found = shutil.which("gmail")
    if found:
        return found
    if DEFAULT_GMAIL_CLI.exists() and os.access(DEFAULT_GMAIL_CLI, os.X_OK):
        return str(DEFAULT_GMAIL_CLI)
    return None


def _fetch_via_gmail_cli(company: str, since_epoch: float) -> Tuple[Optional[str], str]:
    gmail_bin = _find_gmail_cli()
    if not gmail_bin:
        return None, "unavailable"
    try:
        proc = subprocess.run(
            [gmail_bin, "readonly", "read", "from:greenhouse Security code", "--max", "10"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception:
        return None, "unavailable"

    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0 or "no credentials found" in combined.lower():
        return None, "unavailable"

    for msg in _parse_gmail_cli_messages(proc.stdout or ""):
        msg_epoch = _parse_date_epoch(msg.get("date", ""))
        if msg_epoch is not None and msg_epoch < (since_epoch - 90.0):
            continue
        subject = msg.get("subject", "")
        if "security code" not in subject.lower():
            continue
        body = msg.get("body", "")
        if not _company_matches(company, subject, body):
            continue
        code = parse_greenhouse_security_code(body)
        if code:
            return code, "gmail_cli"
    return None, "pending"


def fetch_greenhouse_security_code(
    company: str,
    since_epoch: float,
    timeout_s: int = 35,
    poll_interval_s: float = 4.0,
    env_path: Path = DEFAULT_HERMES_ENV,
) -> Tuple[Optional[str], str]:
    """Poll Gmail (IMAP app password first, then Antigravity gmail CLI) for a Greenhouse OTP."""
    env = _load_env(env_path)
    email_addr = (env.get("GMAIL_USER") or env.get("PRIMARY_GOOGLE_EMAIL") or "").strip()
    app_password = (env.get("GMAIL_APP_PASSWORD") or "").strip()
    imap_configured = bool(email_addr and app_password)
    cli_available = _find_gmail_cli() is not None

    deadline = time.monotonic() + max(timeout_s, 1)
    while True:
        any_reader_worked = imap_configured

        if imap_configured:
            code, status = _fetch_via_imap(company, since_epoch, email_addr, app_password)
            if code:
                return code, status

        if cli_available:
            code, status = _fetch_via_gmail_cli(company, since_epoch)
            if code:
                return code, status
            if status == "unavailable":
                cli_available = False
            else:
                any_reader_worked = True

        if not any_reader_worked:
            return None, "no_email_reader_configured"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout"
        time.sleep(min(poll_interval_s, remaining))
