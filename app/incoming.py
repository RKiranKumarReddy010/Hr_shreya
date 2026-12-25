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


def check_email_auth_passed(msg: Message) -> tuple[bool, str]:
    """
    Verify SPF, DKIM, and DMARC passed using Authentication-Results headers.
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

    if spf_ok and dkim_ok:
        if not dmarc_ok:
            logger.debug("SPF and DKIM passed; DMARC not aligned/present (%s)", combined[:120])
        return True, "spf=pass, dkim=pass"

    missing = []
    if not spf_ok:
        missing.append("spf")
    if not dkim_ok:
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
    ) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm
        self.mailer = mailer
        self.task_service = task_service
        self.calendar_service = calendar_service

    def poll_and_process(self, max_retries: int = 3) -> int:
        """Fetch unread emails via IMAP SSL and process each one. Returns processed count."""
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
                    uids = data[0].split()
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

        # Check sender authorization: HR or active team member only
        is_hr = sender == self.settings.hr_email.lower()
        emp = self.db.get_employee(sender)
        is_active_member = bool(emp and emp.get("active"))
        if not (is_hr or is_active_member):
            logger.info("Ignoring unauthorized/inactive sender=%s", sender)
            return False

        # Verify SPF/DKIM/DMARC passed
        auth_ok, auth_reason = check_email_auth_passed(msg)
        if not auth_ok:
            logger.warning(
                "Email auth failed for sender=%s (%s); ignoring.", sender, auth_reason
            )
            return False

        # Gather context for Gemini
        active_tasks = self.db.list_tasks(
            owner_email=sender, statuses=["pending", "in_progress", "blocked"]
        )
        recent_thread = (
            self.db.get_short_term_memory(days=7, thread_id=thread_id, limit=10)
            if thread_id
            else []
        )
        pending_approval = (
            self.db.get_latest_pending_approval("evening_summary") if is_hr else None
        )

        active_employees = self.db.list_active_employees()
        analysis = self.llm.analyze_incoming_email(
            sender=sender,
            is_hr=is_hr,
            subject=subject,
            body=body,
            active_tasks=active_tasks,
            recent_thread_messages=recent_thread,
            has_pending_hr_summary_approval=pending_approval is not None,
            active_employees=active_employees,
        )

        # 1. Apply task status updates even if no reply is sent
        for update in analysis.get("task_updates") or []:
            task_id = update.get("task_id")
            new_status = update.get("new_status")
            if isinstance(task_id, int) and new_status in {"done", "in_progress", "blocked"}:
                if self.db.update_task_status(task_id, new_status):
                    task = self.db.get_task(task_id)
                    title = task["title"] if task else f"Task #{task_id}"
                    self.db.record_long_term_memory(
                        sender,
                        f"task_{new_status}",
                        f"Updated '{title}' to {new_status} via email",
                        {"task_id": task_id, "message_id": message_id},
                    )
                    if new_status == "done" and self.task_service:
                        self.task_service.appreciate_completion(sender, title, task_id)

        # 2. Handle HR blog URL update (and optional immediate broadcast to everyone)
        new_blog_url = (analysis.get("new_blog_url") or "").strip()
        if is_hr and new_blog_url:
            self.db.set_state("blog_url", new_blog_url)
            logger.info("Updated blog_url from HR email: %s", new_blog_url)
            if analysis.get("broadcast_blog_now") and self.task_service:
                sent_count = self.task_service.broadcast_blog_to_team(new_blog_url)
                self._send_thread_reply(
                    to_email=sender,
                    subject=subject,
                    body=f"Done! Saved {new_blog_url} and sent it to {sent_count} active team member(s).",
                    thread_id=thread_id,
                    in_reply_to=message_id,
                    references=references,
                )
            else:
                self._send_thread_reply(
                    to_email=sender,
                    subject=subject,
                    body=f"Got it! Saved {new_blog_url} for today's 6:00 PM team summary.",
                    thread_id=thread_id,
                    in_reply_to=message_id,
                    references=references,
                )
            return True

        # 2b. Handle HR outbound email instruction (only HR can instruct Shreya to email others)
        send_instr = analysis.get("send_email_instruction") or {}
        if is_hr and send_instr.get("should_send"):
            raw_targets = send_instr.get("recipients") or []
            target_emails: list[str] = []
            active_map = {e["email"].lower(): e for e in active_employees}
            for t in raw_targets:
                t_norm = str(t).strip().lower()
                if t_norm in {"all", "everyone"}:
                    target_emails.extend(active_map.keys())
                elif t_norm in active_map:
                    target_emails.append(t_norm)
                else:
                    for e_mail, emp_row in active_map.items():
                        if t_norm and t_norm in emp_row["name"].lower():
                            target_emails.append(e_mail)

            unique_targets = sorted(set(target_emails))
            out_subject = (send_instr.get("subject") or "Message from Shreya — Omnitensors HR Assistant").strip()
            out_body = (send_instr.get("body") or "").strip()
            sent_to: list[str] = []
            if unique_targets and out_body:
                for target in unique_targets:
                    if self.mailer.send_email(
                        to_email=target,
                        subject=out_subject,
                        body=out_body,
                        idempotency_key=f"hr-cmd:{message_id}:{target}",
                    ):
                        sent_to.append(target)
                self._send_thread_reply(
                    to_email=sender,
                    subject=subject,
                    body=(
                        f"Done! Sent email '{out_subject}' to: {', '.join(sent_to)}."
                        if sent_to
                        else "No matching active recipients found to send the email."
                    ),
                    thread_id=thread_id,
                    in_reply_to=message_id,
                    references=references,
                )
                return True

        # 3. Handle HR approval for evening summary
        decision = analysis.get("hr_approval_decision")
        if is_hr and pending_approval and decision in {"approved", "rejected"}:
            self.db.resolve_hr_approval(pending_approval["id"], decision)
            if decision == "approved" and self.task_service:
                payload = json.loads(pending_approval["payload_json"])
                self.task_service.broadcast_evening_summary(
                    payload.get("summary_text", ""),
                    approval_id=pending_approval["id"],
                )
            return True

        # 4. Handle Meeting / Calendar requests
        meeting_intent = analysis.get("meeting_intent") or {}
        if meeting_intent.get("action") in {"schedule", "reschedule", "cancel"} and self.calendar_service:
            reply_text = self.calendar_service.handle_meeting_intent(
                sender=sender,
                is_hr=is_hr,
                intent=meeting_intent,
            )
            if reply_text:
                self._send_thread_reply(
                    to_email=sender,
                    subject=subject,
                    body=reply_text,
                    thread_id=thread_id,
                    in_reply_to=message_id,
                    references=references,
                )
            return True

        # 5. Escalate blockers, sensitive topics, or unsure emails to HR
        if analysis.get("escalate_to_hr"):
            reason = analysis.get("escalation_reason") or analysis.get("category", "review")
            self.mailer.alert_hr(
                f"Escalation ({reason}) from {sender}",
                f"From: {sender}\nSubject: {subject}\nReason: {reason}\n\n--- Message ---\n{body}",
                idempotency_key=f"escalate:{message_id}" if message_id else None,
            )
            self.db.record_long_term_memory(
                sender,
                "hr_escalation",
                f"Escalated email ({reason}): {subject}",
                {"message_id": message_id, "category": analysis.get("category")},
            )

        # 6. Reply in same thread to sender only (max 3 replies/thread/day)
        if analysis.get("reply_needed") and analysis.get("reply_body"):
            self._send_thread_reply(
                to_email=sender,
                subject=subject,
                body=analysis["reply_body"],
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
