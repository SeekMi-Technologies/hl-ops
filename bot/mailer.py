"""Customer email for self-serve registration, sent over SMTP (hl-ops #160).

The landing page renders every email into its outbox; the bot only delivers. The
account is the fleet's Google Workspace sender — the SAME shared secrets
`smtp_google_username` / `smtp_google_password` the org cores use (base.toml
[mail_google]), decrypted from shared/secrets.enc with the bot's age key. So there is no
second copy of the password to rotate, and it never reaches Cloudflare.

Proven 2026-11-02 from this container: smtp.gmail.com:587 STARTTLS, From
noreply@stevinhq.com (a verified send-as alias), SPF/DKIM/DMARC pass.

Bodies are never logged: verification emails carry a live link.
"""
from __future__ import annotations

import asyncio
import logging
import os
import smtplib
import ssl
import subprocess
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from pathlib import Path

log = logging.getLogger("fleetbot.mailer")


class MailError(Exception):
    """A send failed; the outbox row stays unsent and is retried."""


@dataclass(frozen=True)
class SmtpSettings:
    host: str = "smtp.gmail.com"
    port: int = 587
    sender: str = "Stevin <noreply@stevinhq.com>"
    reply_to: str = "support@stevinhq.com"


def read_credentials(repo_dir: Path, age_key: str) -> tuple[str, str]:
    """(username, password) from shared/secrets.enc. Plaintext stays in memory."""
    result = subprocess.run(
        ["sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
         "shared/secrets.enc"],
        cwd=repo_dir, capture_output=True, timeout=30,
        env={**{k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
             "SOPS_AGE_KEY": age_key},
    )
    if result.returncode != 0:
        raise MailError(f"decrypting shared/secrets.enc failed: {result.stderr.decode()[-300:]}")
    fields = dict(line.split("=", 1) for line in result.stdout.decode().splitlines() if "=" in line)
    user = fields.get("smtp_google_username", "").strip()
    password = fields.get("smtp_google_password", "").strip()
    if not (user and password):
        raise MailError("shared/secrets.enc has no smtp_google_username/smtp_google_password")
    return user, password


def build_message(settings: SmtpSettings, to: str, subject: str, text: str,
                  html: str) -> EmailMessage:
    # Header injection guard: the address and subject come from the landing page, which
    # validates them — refuse anything with a line break anyway.
    for value in (to, subject):
        if "\r" in value or "\n" in value:
            raise MailError("line break in a header value")
    msg = EmailMessage()
    msg["From"] = settings.sender
    msg["To"] = to
    msg["Reply-To"] = settings.reply_to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    domain = parseaddr(settings.sender)[1].rpartition("@")[2] or "localhost"
    msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


class Mailer:
    def __init__(self, settings: SmtpSettings, credentials, *, dry_run: bool = False) -> None:
        """`credentials` is a zero-arg callable returning (username, password); it is
        called lazily and again after an authentication failure (a rotated secret).
        dry_run logs instead of sending — a rehearsal bot must never email a customer."""
        self.settings = settings
        self._load = credentials
        self._creds: tuple[str, str] | None = None
        self.dry_run = dry_run

    def _send_sync(self, msg: EmailMessage) -> None:
        if self._creds is None:
            self._creds = self._load()
        user, password = self._creds
        try:
            with smtplib.SMTP(self.settings.host, self.settings.port, timeout=30) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(user, password)
                refused = smtp.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            self._creds = None  # re-read on the next attempt
            raise MailError(f"SMTP auth failed: {exc.smtp_code}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"SMTP: {type(exc).__name__}: {exc}") from exc
        if refused:
            raise MailError(f"recipient refused: {list(refused.values())[0]}")

    async def send(self, *, to: str, subject: str, text: str, html: str) -> None:
        msg = build_message(self.settings, to, subject, text, html)
        if self.dry_run:
            log.info("DRY RUN — not sending %r to %s", subject[:60], to)
            return
        await asyncio.get_running_loop().run_in_executor(None, self._send_sync, msg)
        log.info("sent %r to %s", subject[:60], formataddr(("", to)))
