"""Sending sign-in codes by email, through Resend (https://resend.com).

    RESEND_API_KEY     the Resend API key (in /etc/rigsby/env on EC2; never in the repo)
    RIGSBY_MAIL_FROM   sender, default "Rigsby <no-reply@rigsby.rahulbaradol.in>" (a domain verified in Resend)
    RIGSBY_MAIL=console  print codes to the server log instead of mailing them (local testing only)
"""

from __future__ import annotations

import html
import logging
import os

import httpx

RESEND_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "Rigsby <no-reply@rigsby.rahulbaradol.in>"
ROLE_NAMES = {"laptop": "a laptop", "phone": "your phone"}

log = logging.getLogger("rigsby.mail")


class MailError(Exception):
    pass


def message(code: str, role: str, minutes: int) -> tuple[str, str, str]:
    """(subject, text, html) for a sign-in code."""
    who = ROLE_NAMES.get(role, "a device")
    subject = f"Your Rigsby sign-in code: {code}"
    text = (f"Your Rigsby sign-in code is {code}\n\n"
            f"Enter it to sign in {who}. It expires in {minutes} minutes.\n\n"
            "If you didn't try to sign in to Rigsby, ignore this email; nothing changes without the code.\n")
    body = (f'<div style="font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;color:#16181d;max-width:460px">'
            f"<p>Your Rigsby sign-in code is</p>"
            f'<p style="font:600 30px/1.2 ui-monospace,Menlo,monospace;letter-spacing:6px;margin:8px 0 16px">{html.escape(code)}</p>'
            f"<p>Enter it to sign in {html.escape(who)}. It expires in {minutes} minutes.</p>"
            f'<p style="color:#646b78;font-size:13px">If you didn\'t try to sign in to Rigsby, ignore this email; '
            f"nothing changes without the code.</p></div>")
    return subject, text, body


class ResendMailer:
    def __init__(self, api_key: str, sender: str = DEFAULT_FROM, transport: httpx.BaseTransport | None = None):
        self.api_key = api_key
        self.sender = sender
        self.transport = transport

    def send_code(self, to: str, code: str, role: str, minutes: int) -> None:
        subject, text, body = message(code, role, minutes)
        try:
            with httpx.Client(timeout=15, transport=self.transport) as client:
                r = client.post(RESEND_URL, headers={"Authorization": f"Bearer {self.api_key}"},
                                json={"from": self.sender, "to": [to], "subject": subject, "text": text, "html": body})
        except httpx.HTTPError as e:
            raise MailError(f"could not reach Resend: {e}") from e
        if r.status_code >= 300:
            raise MailError(f"Resend refused the email ({r.status_code}): {r.text[:200]}")


class ConsoleMailer:
    def send_code(self, to: str, code: str, role: str, minutes: int) -> None:
        log.warning("RIGSBY_MAIL=console: sign-in code for %s (%s) is %s", to, role, code)
        print(f"[RIGSBY_MAIL=console] sign-in code for {to} ({role}): {code}", flush=True)


def from_env():
    """The configured mailer, or None when there is none."""
    if os.environ.get("RIGSBY_MAIL") == "console":
        return ConsoleMailer()
    key = os.environ.get("RESEND_API_KEY", "").strip()
    if key:
        return ResendMailer(key, os.environ.get("RIGSBY_MAIL_FROM", DEFAULT_FROM))
    return None
