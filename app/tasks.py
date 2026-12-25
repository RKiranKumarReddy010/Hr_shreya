from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

from app.config import Settings
from app.db import Database
from app.llm import GeminiClient
from app.mailer import Mailer

logger = logging.getLogger("shreya.tasks")


class TaskService:
    """Manages daily briefings, evening summaries, task reminders, follow-ups, and appreciation."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        llm: GeminiClient,
        mailer: Mailer,
    ) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm
        self.mailer = mailer

    def _now(self) -> datetime:
        return datetime.now(self.settings.tz)

    def _parse_dt(self, value: str) -> datetime | None:
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=self.settings.tz)
            return dt.astimezone(self.settings.tz)
        except ValueError:
            return None

    def send_morning_briefings(self) -> int:
        """9:00 AM daily briefing: greet each active employee with tasks + today's meetings."""
        now = self._now()
        today_str = now.strftime("%Y-%m-%d")
        employees = self.db.list_active_employees()
        events = self.db.list_scheduled_events()
        sent_count = 0

        for emp in employees:
            email = emp["email"]
            name = emp["name"]
            tasks = self.db.list_tasks(
                owner_email=email, statuses=["pending", "in_progress", "blocked"]
            )

            overdue: list[str] = []
            due_today: list[str] = []
            pending: list[str] = []

            for t in tasks:
                dl = self._parse_dt(t["deadline"])
                line = f"- [{t['status']}] {t['title']} (Deadline: {t['deadline']})"
                if dl and dl.date() < now.date():
                    overdue.append(line)
                elif dl and dl.date() == now.date():
                    due_today.append(line)
                else:
                    pending.append(line)

            todays_meetings: list[str] = []
            for ev in events:
                ev_dt = self._parse_dt(ev["start_time"])
                if not ev_dt or ev_dt.date() != now.date():
                    continue
                attendees = json.loads(ev.get("attendees_json") or "[]")
                if email in attendees or ev["organizer_email"] == email:
                    meet_part = f" | Meet: {ev['meet_link']}" if ev.get("meet_link") else ""
                    todays_meetings.append(
                        f"- {ev['title']} at {ev_dt.strftime('%I:%M %p')}{meet_part}"
                    )

            sections = [f"Good morning {name},\n\nHere is your briefing for {today_str}:"]
            if overdue:
                sections.append("Overdue Tasks:\n" + "\n".join(overdue))
            if due_today:
                sections.append("Due Today:\n" + "\n".join(due_today))
            if pending:
                sections.append("Pending Tasks:\n" + "\n".join(pending))
            if not (overdue or due_today or pending):
                sections.append("Tasks: You have no open tasks right now.")

            if todays_meetings:
                sections.append("Today's Meetings:\n" + "\n".join(todays_meetings))
            else:
                sections.append("Today's Meetings: None scheduled.")

            sections.append("Have a productive day!\n— Shreya, Omnitensors HR Assistant")
            body = "\n\n".join(sections)

            msg_id = self.mailer.send_email(
                to_email=email,
                subject=f"Good Morning {name} — Daily Tasks & Meetings ({today_str})",
                body=body,
                idempotency_key=f"morning:{email}:{today_str}",
            )
            if msg_id:
                sent_count += 1

        return sent_count

    def prepare_evening_summary(self) -> int | None:
        """
        After 6:00 PM: draft positive team summary (naming nobody as late/blocked)
        and send to HR for approval before broadcasting.
        """
        now = self._now()
        today_str = now.strftime("%Y-%m-%d")
        done_tasks = self.db.list_tasks(statuses=["done"])
        completed_today = sum(
            1
            for t in done_tasks
            if (t.get("completed_at") or "").startswith(today_str)
        )
        active_employees = self.db.list_active_employees()
        blog_url = self.db.get_state("blog_url") or self.settings.blog_url

        summary_text = self.llm.draft_evening_summary(
            completed_count=completed_today,
            total_active=len(active_employees),
            blog_url=blog_url,
        )

        approval_id = self.db.create_hr_approval(
            "evening_summary",
            {"summary_text": summary_text, "date": today_str},
        )
        hr_body = (
            f"Hi HR,\n\nHere is the draft 6:00 PM team summary for {today_str} for your approval:\n\n"
            f"--- DRAFT ---\n{summary_text}\n--- END DRAFT ---\n\n"
            "Reply with 'approve' to send this to all active team members, or 'reject' to hold it."
        )
        msg_id = self.mailer.send_email(
            to_email=self.settings.hr_email,
            subject=f"[Approval Needed] Evening Team Summary ({today_str})",
            body=hr_body,
            idempotency_key=f"evening-approval:{today_str}",
        )
        logger.info("Requested HR approval #%d for evening summary (msg_id=%s)", approval_id, msg_id)
        return approval_id

    def broadcast_evening_summary(self, summary_text: str, *, approval_id: int) -> int:
        """Send approved evening summary to all active employees."""
        today_str = self._now().strftime("%Y-%m-%d")
        sent = 0
        for emp in self.db.list_active_employees():
            msg_id = self.mailer.send_email(
                to_email=emp["email"],
                subject=f"Omnitensors Daily Wrap-Up ({today_str})",
                body=summary_text,
                idempotency_key=f"evening-broadcast:{approval_id}:{emp['email']}",
            )
            if msg_id:
                sent += 1
        return sent

    def broadcast_blog_to_team(self, blog_url: str) -> int:
        """Send a blog link shared by HR to all active employees."""
        today_str = self._now().strftime("%Y-%m-%d")
        sent = 0
        for emp in self.db.list_active_employees():
            msg_id = self.mailer.send_email(
                to_email=emp["email"],
                subject=f"Omnitensors Learning Blog ({today_str})",
                body=(
                    f"Hi {emp['name']},\n\n"
                    "Here is a blog post shared for our team's learning:\n"
                    f"{blog_url}\n\n"
                    "— Shreya, Omnitensors HR Assistant"
                ),
                idempotency_key=f"blog-broadcast:{today_str}:{blog_url}:{emp['email']}",
            )
            if msg_id:
                sent += 1
        return sent

    def run_task_reminders_and_followups(self) -> int:
        """
        - Remind before deadlines (within 24h) and when overdue (once/day)
        - Follow up daily on short-term tasks and weekly on long-term tasks
        """
        now = self._now()
        today_str = now.strftime("%Y-%m-%d")
        open_tasks = self.db.list_tasks(statuses=["pending", "in_progress", "blocked"])
        actions = 0

        for task in open_tasks:
            task_id = int(task["id"])
            owner = task["owner_email"]
            emp = self.db.get_employee(owner)
            if not emp or not emp.get("active"):
                continue

            dl = self._parse_dt(task["deadline"])
            last_reminded = self._parse_dt(task["last_reminded_at"]) if task.get("last_reminded_at") else None
            reminded_today = bool(last_reminded and last_reminded.date() == now.date())

            # 1. Deadline reminders (upcoming within 24h or overdue)
            if dl and not reminded_today:
                if dl < now:
                    msg_id = self.mailer.send_email(
                        to_email=owner,
                        subject=f"Overdue Task Reminder: {task['title']}",
                        body=(
                            f"Hi {emp['name']},\n\n"
                            f"Your task '{task['title']}' had a deadline of {task['deadline']} and is currently overdue. "
                            "Please share a quick update or let me know if you are facing any blocker.\n\n"
                            "— Shreya"
                        ),
                        idempotency_key=f"overdue:{task_id}:{today_str}",
                    )
                    if msg_id:
                        self.db.mark_task_reminded(task_id)
                        actions += 1
                elif dl - now <= timedelta(hours=24):
                    msg_id = self.mailer.send_email(
                        to_email=owner,
                        subject=f"Upcoming Deadline Reminder: {task['title']}",
                        body=(
                            f"Hi {emp['name']},\n\n"
                            f"Friendly reminder that '{task['title']}' is due by {task['deadline']}. "
                            "Let me know if you need any support!\n\n— Shreya"
                        ),
                        idempotency_key=f"due-soon:{task_id}:{today_str}",
                    )
                    if msg_id:
                        self.db.mark_task_reminded(task_id)
                        actions += 1

            # 2. Periodic follow-ups: daily for short_term, weekly for long_term
            last_fu = self._parse_dt(task["last_followup_at"]) if task.get("last_followup_at") else None
            created_dt = self._parse_dt(task["created_at"]) or now
            ref_dt = last_fu or created_dt
            interval = timedelta(days=1) if task["task_type"] == "short_term" else timedelta(days=7)

            if now - ref_dt >= interval:
                cadence_label = "daily" if task["task_type"] == "short_term" else "weekly"
                msg_id = self.mailer.send_email(
                    to_email=owner,
                    subject=f"Quick Check-in: {task['title']}",
                    body=(
                        f"Hi {emp['name']},\n\n"
                        f"Checking in ({cadence_label}) on '{task['title']}'. "
                        "How is it going, and is there any problem or blocker I can help with?\n\n"
                        "— Shreya"
                    ),
                    idempotency_key=f"followup:{task_id}:{today_str}",
                )
                if msg_id:
                    self.db.mark_task_followed_up(task_id)
                    actions += 1

        return actions

    def appreciate_completion(self, owner_email: str, task_title: str, task_id: int) -> str | None:
        """Send an appreciation email when an employee completes a task."""
        emp = self.db.get_employee(owner_email)
        name = emp["name"] if emp else owner_email
        return self.mailer.send_email(
            to_email=owner_email,
            subject=f"Great job completing: {task_title}!",
            body=(
                f"Hi {name},\n\n"
                f"Awesome work completing '{task_title}'! Thank you for keeping things moving forward.\n\n"
                "— Shreya, Omnitensors HR Assistant"
            ),
            idempotency_key=f"appreciate:{task_id}",
        )

    def dispatch_scheduled_emails(self) -> int:
        """Send any scheduled_emails whose send_at <= now."""
        now_iso = self._now().isoformat()
        due = self.db.get_due_scheduled_emails(now_iso)
        sent = 0
        for item in due:
            sid = int(item["id"])
            msg_id = self.mailer.send_email(
                to_email=item["recipient"],
                subject=item["subject"],
                body=item["body"],
                idempotency_key=f"scheduled-email:{sid}",
            )
            if msg_id:
                self.db.mark_scheduled_email_status(sid, "sent")
                sent += 1
            else:
                self.db.mark_scheduled_email_status(sid, "failed")
        return sent
