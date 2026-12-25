from __future__ import annotations

import html
import logging
import smtplib
import time
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from app.config import Settings
from app.db import Database

logger = logging.getLogger("shreya.mailer")


def _format_html_email(plain_body: str, sender_name: str) -> str:
    """Render clean, structured HTML from plain-text paragraphs and bullet lines."""
    blocks: list[str] = []
    list_items: list[str] = []

    def flush_list() -> None:
        if list_items:
            blocks.append("<ul style='margin:8px 0 12px 20px;padding:0;'>" + "".join(list_items) + "</ul>")
            list_items.clear()

    for raw_line in plain_body.strip().splitlines():
        line = raw_line.strip()
        if not line:
            flush_list()
            continue
        if line.startswith(("- ", "* ", "• ")):
            item_text = html.escape(line[2:].strip())
            list_items.append(f"<li style='margin:4px 0;'>{item_text}</li>")
        else:
            flush_list()
            blocks.append(f"<p style='margin:0 0 10px 0;'>{html.escape(line)}</p>")
    flush_list()

    content_html = "\n".join(blocks)
    return (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;"
        "font-size:14px;line-height:1.55;color:#1f2937;background:#ffffff;margin:0;padding:16px;'>"
        "<div style='max-width:600px;margin:0 auto;border:1px solid #e5e7eb;border-radius:8px;padding:20px;'>"
        f"{content_html}"
        "<hr style='border:none;border-top:1px solid #e5e7eb;margin:16px 0 10px 0;'>"
        f"<p style='font-size:12px;color:#6b7280;margin:0;'>{html.escape(sender_name)} | Omnitensors</p>"
        "</div></body></html>"
    )


class EmailDeliveryError(Exception):
    """Raised when SMTP fails after retries."""


class Mailer:
    """SMTP SSL (port 465) sender with idempotency, retries, TEST_RECIPIENT redirect, and DRY_RUN."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    def send_email(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        idempotency_key: str | None = None,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
        max_retries: int = 3,
    ) -> str | None:
        """
        Send an email via SMTP SSL (or simulate in DRY_RUN).
        Returns the generated Message-ID if sent/dry-run, or None if skipped/failed.
        """
        if idempotency_key and self.db.has_sent_idempotency_key(idempotency_key):
            logger.info("Skipping duplicate email for idempotency_key=%s", idempotency_key)
            return None

        original_recipient = to_email.strip().lower()
        effective_recipient = (
            self.settings.test_recipient.strip().lower()
            if self.settings.test_recipient
            else original_recipient
        )
        effective_subject = subject
        if self.settings.test_recipient and effective_recipient != original_recipient:
            effective_subject = f"[TEST -> {original_recipient}] {subject}"

        message_id = make_msgid(domain="gmail.com")
        effective_thread_id = thread_id or message_id

        from_addr = self.settings.from_email or self.settings.email_address
        msg = EmailMessage()
        msg["From"] = formataddr((self.settings.from_name, from_addr))
        msg["Reply-To"] = from_addr
        msg["To"] = effective_recipient
        msg["Subject"] = effective_subject
        msg["Message-ID"] = message_id
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references
        elif in_reply_to:
            msg["References"] = in_reply_to
        msg.set_content(body)
        msg.add_alternative(_format_html_email(body, self.settings.from_name), subtype="html")

        if self.settings.dry_run:
            logger.info(
                "[DRY_RUN] Would send email to=%s (orig=%s) subject=%r message_id=%s",
                effective_recipient,
                original_recipient,
                effective_subject,
                message_id,
            )
            self.db.log_email(
                direction="sent",
                message_id=message_id,
                thread_id=effective_thread_id,
                in_reply_to=in_reply_to,
                sender=self.settings.email_address,
                recipient=effective_recipient,
                original_recipient=original_recipient,
                subject=effective_subject,
                body=body,
                status="dry_run",
                idempotency_key=idempotency_key,
            )
            return message_id

        last_exc: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                with smtplib.SMTP_SSL(
                    self.settings.smtp_host,
                    self.settings.smtp_port,
                    timeout=20,
                ) as server:
                    server.login(self.settings.email_address, self.settings.email_password)
                    server.send_message(msg)

                logger.info(
                    "[EMAIL] Sent to=%s (orig=%s) subject=%r message_id=%s",
                    effective_recipient,
                    original_recipient,
                    effective_subject,
                    message_id,
                )
                self.db.log_email(
                    direction="sent",
                    message_id=message_id,
                    thread_id=effective_thread_id,
                    in_reply_to=in_reply_to,
                    sender=self.settings.email_address,
                    recipient=effective_recipient,
                    original_recipient=original_recipient,
                    subject=effective_subject,
                    body=body,
                    status="sent",
                    idempotency_key=idempotency_key,
                )
                return message_id

            except smtplib.SMTPAuthenticationError as exc:
                logger.critical(
                    "SMTP authentication failed for %s: %s. Check EMAIL_PASSWORD in .env.",
                    self.settings.email_address,
                    exc,
                )
                self.db.log_email(
                    direction="sent",
                    message_id=message_id,
                    thread_id=effective_thread_id,
                    in_reply_to=in_reply_to,
                    sender=self.settings.email_address,
                    recipient=effective_recipient,
                    original_recipient=original_recipient,
                    subject=effective_subject,
                    body=body,
                    status="failed",
                    idempotency_key=None,
                )
                return None

            except (smtplib.SMTPException, OSError, TimeoutError) as exc:
                last_exc = exc
                logger.warning(
                    "SMTP attempt %d/%d failed (%s). Retrying...",
                    attempt,
                    max_retries,
                    exc,
                )
                if attempt < max_retries:
                    time.sleep(2 ** (attempt - 1))

        logger.error("Email service appears down after %d attempts: %s", max_retries, last_exc)
        self.db.log_email(
            direction="sent",
            message_id=message_id,
            thread_id=effective_thread_id,
            in_reply_to=in_reply_to,
            sender=self.settings.email_address,
            recipient=effective_recipient,
            original_recipient=original_recipient,
            subject=effective_subject,
            body=body,
            status="failed",
            idempotency_key=None,
        )
        return None

    def alert_hr(self, subject: str, body: str, idempotency_key: str | None = None) -> str | None:
        """Send an alert or escalation directly to HR."""
        return self.send_email(
            to_email=self.settings.hr_email,
            subject=f"[HR Alert] {subject}",
            body=body,
            idempotency_key=idempotency_key,
        )
