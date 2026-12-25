from __future__ import annotations

import email
import imaplib
import json
import logging
import re
import time
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr
from typing import TYPE_CHECKING, Any

from app.config import Settings
from app.db import Database
from app.llm import GeminiClient
from app.mailer import Mailer

if TYPE_CHECKING:
    from app.agent.graph import ShreyaAgent
    from app.calendar_meet import CalendarMeetService
    from app.tasks import TaskService

logger = logging.getLogger("shreya.incoming")


def decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, encoding in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(encoding or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def extract_plain_body(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "").lower()
            if content_type == "text/plain" and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace").strip()
        return ""
    payload = msg.get_payload(decode=True)
    if payload is not None:
        charset = msg.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace").strip()
    return ""


def check_email_auth_passed(msg: Message, *, strict_dkim: bool = True) -> tuple[bool, str]:
    """
    Verify SPF (and DKIM when strict_dkim=True) passed using Authentication-Results headers.
    Returns (passed, reason).
    """
    auth_headers = msg.get_all("Authentication-Results", []) + msg.get_all(
        "ARC-Authentication-Results", []
    )
    if not auth_headers:
        return False, "Missing Authentication-Results header"

    combined = " ; ".join(auth_headers).lower()
    spf_ok = bool(re.search(r"\bspf=pass\b", combined))
    dkim_ok = bool(re.search(r"\bdkim=pass\b", combined))
    dmarc_ok = bool(re.search(r"\bdmarc=(pass|bestguesspass)\b", combined))

    if spf_ok and (dkim_ok or not strict_dkim):
        if not dkim_ok or not dmarc_ok:
            logger.debug("SPF passed (dkim=%s, dmarc=%s)", dkim_ok, dmarc_ok)
        return True, "spf=pass" + (", dkim=pass" if dkim_ok else "")

    missing = []
    if not spf_ok:
        missing.append("spf")
    if strict_dkim and not dkim_ok:
        missing.append("dkim")
    return False, f"Failed/missing auth checks: {', '.join(missing)}"


def is_auto_reply_or_newsletter(msg: Message) -> bool:
    """Detect automated/bulk messages via standard email headers."""
    auto_submitted = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return True
    precedence = (msg.get("Precedence") or "").strip().lower()
    if precedence in {"bulk", "junk", "list", "auto_reply"}:
        return True
    if msg.get("List-Unsubscribe") or msg.get("List-Id"):
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    return False


class IncomingMailProcessor:
    """IMAP SSL (port 993) poller and Gemini-driven email handler."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        llm: GeminiClient,
        mailer: Mailer,
        task_service: TaskService | None = None,
        calendar_service: CalendarMeetService | None = None,
        agent: ShreyaAgent | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm
        self.mailer = mailer
        if agent is None:
            from app.agent.graph import ShreyaAgent as _ShreyaAgent

            self.agent = _ShreyaAgent(
                settings=settings,
                db=db,
                mailer=mailer,
                llm_fallback=llm,
                task_service=task_service,
                calendar_service=calendar_service,
            )
        else:
            self.agent = agent

    @property
    def task_service(self) -> TaskService | None:
        return self.agent.task_service

    @task_service.setter
    def task_service(self, value: TaskService | None) -> None:
        self.agent.task_service = value

    @property
    def calendar_service(self) -> CalendarMeetService | None:
        return self.agent.calendar_service

    @calendar_service.setter
    def calendar_service(self, value: CalendarMeetService | None) -> None:
        self.agent.calendar_service = value

    def poll_and_process(self, max_retries: int = 3, max_messages: int = 5) -> int:
        """Fetch unread emails via IMAP SSL and process up to max_messages. Returns processed count."""
        raw_messages: list[bytes] = []
        last_exc: Exception | None = None

        for attempt in range(1, max_retries + 1):
            try:
                with imaplib.IMAP4_SSL(
                    self.settings.imap_host, self.settings.imap_port
                ) as imap:
                    imap.login(self.settings.email_address, self.settings.email_password)
                    imap.select("INBOX")
                    status, data = imap.search(None, "UNSEEN")
                    if status != "OK" or not data or not data[0]:
                        return 0
                    uids = data[0].split()[-max_messages:]
                    for uid in uids:
                        st, msg_data = imap.fetch(uid, "(RFC822)")
                        if st == "OK" and msg_data and isinstance(msg_data[0], tuple):
                            raw_messages.append(msg_data[0][1])
                break
            except imaplib.IMAP4.error as exc:
                err_str = str(exc).lower()
                if "authentication" in err_str or "invalid credentials" in err_str:
                    logger.critical(
                        "IMAP login failed for %s: %s", self.settings.email_address, exc
                    )
                    self.mailer.alert_hr(
                        "IMAP Login Failure",
                        f"Shreya could not log in to IMAP ({self.settings.email_address}). "
                        "Please check the Gmail App Password.",
                        idempotency_key=f"imap-auth-fail-{int(time.time() // 3600)}",
                    )
                    return 0
                last_exc = exc
                logger.warning("IMAP attempt %d/%d failed (%s).", attempt, max_retries, exc)
                if attempt < max_retries:
                    time.sleep(2 ** (attempt - 1))
            except (OSError, TimeoutError) as exc:
                last_exc = exc
                logger.warning("IMAP connection attempt %d/%d failed (%s).", attempt, max_retries, exc)
                if attempt < max_retries:
                    time.sleep(2 ** (attempt - 1))
        else:
            logger.error("IMAP appears down after %d attempts: %s", max_retries, last_exc)
            return 0

        processed = 0
        for raw_bytes in raw_messages:
            msg = email.message_from_bytes(raw_bytes)
            if self.process_message(msg):
                processed += 1
        return processed

    def watch_inbox_idle(self, stop_event: Any = None, idle_timeout_sec: int = 600) -> None:
        """
        Keep an IMAP IDLE (RFC 2177) connection open to respond immediately when new mail arrives.
        Automatically reconnects on network drops.
        """
        logger.info("Starting IMAP IDLE real-time listener on %s:%s", self.settings.imap_host, self.settings.imap_port)
        while not (stop_event and stop_event.is_set()):
            try:
                # Process any unread mail before entering IDLE
                self.poll_and_process()

                with imaplib.IMAP4_SSL(
                    self.settings.imap_host, self.settings.imap_port
                ) as imap:
                    imap.login(self.settings.email_address, self.settings.email_password)
                    imap.select("INBOX")
                    tag = imap._new_tag()
                    imap.send(tag + b" IDLE\r\n")
                    ack = imap.readline()
                    if not ack.startswith(b"+"):
                        logger.warning("IMAP IDLE not accepted (%r); falling back to 5s wait.", ack)
                        time.sleep(5)
                        continue

                    imap.sock.settimeout(idle_timeout_sec)
                    while not (stop_event and stop_event.is_set()):
                        try:
                            line = imap.readline()
                        except TimeoutError:
                            break
                        if not line:
                            break
                        upper = line.upper()
                        if b"EXISTS" in upper or b"RECENT" in upper:
                            logger.info("[IDLE] New mail notification received; processing immediately.")
                            break

                    try:
                        imap.send(b"DONE\r\n")
                        imap.readline()
                    except Exception:
                        pass

                # Fetch & reply immediately
                self.poll_and_process()
            except imaplib.IMAP4.error as exc:
                logger.warning("IMAP IDLE error (%s); retrying in 5s.", exc)
                time.sleep(5)
            except (OSError, TimeoutError) as exc:
                logger.warning("IMAP IDLE connection dropped (%s); reconnecting in 3s.", exc)
                time.sleep(3)

    def process_message(self, msg: Message) -> bool:
        """Process a single parsed email.Message. Returns True if handled."""
        _, sender_raw = parseaddr(msg.get("From") or "")
        sender = sender_raw.strip().lower()
        message_id = (msg.get("Message-ID") or "").strip()
        in_reply_to = (msg.get("In-Reply-To") or "").strip() or None
        references = (msg.get("References") or "").strip()
        thread_id = (references.split()[0] if references else None) or in_reply_to or message_id
        subject = decode_mime_header(msg.get("Subject"))
        body = extract_plain_body(msg)

        if not sender:
            return False

        # Never process our own emails
        if sender == self.settings.email_address.lower():
            logger.debug("Ignoring own email message_id=%s", message_id)
            return False

        # Deduplicate by Message-ID
        if message_id and self.db.has_message_id(message_id, direction="received"):
            logger.debug("Skipping already-processed message_id=%s", message_id)
            return False

        # Log every received email
        logger.info(
            "[READ] from=%s subject=%r message_id=%s",
            sender,
            subject,
            message_id or "none",
        )
        self.db.log_email(
            direction="received",
            message_id=message_id or None,
            thread_id=thread_id,
            in_reply_to=in_reply_to,
            sender=sender,
            recipient=self.settings.email_address,
            original_recipient=self.settings.email_address,
            subject=subject,
            body=body,
            status="received",
            idempotency_key=f"recv:{message_id}" if message_id else None,
        )

        # Ignore auto-replies / newsletters
        if is_auto_reply_or_newsletter(msg):
            logger.info("Ignoring auto-reply/newsletter from=%s subject=%r", sender, subject)
            return False

        # Check sender authorization: HR, Admin, or active team member only
        is_privileged = self.settings.is_privileged(sender)
        emp = self.db.get_employee(sender)
        is_active_member = bool(emp and emp.get("active"))
        if not (is_privileged or is_active_member):
            logger.info("Ignoring unauthorized/inactive sender=%s", sender)
            return False

        # Verify email auth passed
        auth_ok, auth_reason = check_email_auth_passed(
            msg, strict_dkim=self.settings.strict_dkim
        )
        if not auth_ok:
            logger.warning(
                "Email auth failed for sender=%s (%s); ignoring.", sender, auth_reason
            )
            return False

        reply_needed, reply_body = self.agent.process_email_with_agent(
            sender=sender,
            is_privileged=is_privileged,
            subject=subject,
            body=body,
            message_id=message_id,
            thread_id=thread_id,
        )
        if reply_needed and reply_body:
            self._send_thread_reply(
                to_email=sender,
                subject=subject,
                body=reply_body,
                thread_id=thread_id,
                in_reply_to=message_id,
                references=references,
            )

        return True

    def _send_thread_reply(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        thread_id: str | None,
        in_reply_to: str | None,
        references: str | None,
    ) -> str | None:
        effective_thread = thread_id or in_reply_to or f"thread:{to_email}"
        count_today = self.db.get_thread_reply_count_today(effective_thread)
        if count_today >= 3:
            logger.info(
                "Thread %s reached daily reply limit (%d/3); staying silent.",
                effective_thread,
                count_today,
            )
            return None

        reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        refs = f"{references} {in_reply_to}".strip() if references and in_reply_to else (references or in_reply_to)
        msg_id = self.mailer.send_email(
            to_email=to_email,
            subject=reply_subject,
            body=body,
            thread_id=effective_thread,
            in_reply_to=in_reply_to,
            references=refs,
        )
        if msg_id:
            self.db.increment_thread_reply_count_today(effective_thread)
        return msg_id
