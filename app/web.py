from __future__ import annotations

from pathlib import Path
import logging
from fastapi import FastAPI, HTTPException

from app.calendar_meet import CalendarMeetService
from app.config import get_settings
from app.db import Database
from app.incoming import IncomingMailProcessor
from app.llm import GeminiClient
from app.logging_utils import get_recent_logs
from app.mailer import Mailer
from app.tasks import TaskService

logger = logging.getLogger("shreya.web")


def create_app() -> FastAPI:
    """Optional FastAPI app for health checks and manual/cron triggers."""
    settings = get_settings()
    db = Database(settings.db_file, tz_name=settings.timezone)
    if not db.list_active_employees():
        for candidate in (Path("data/employees.csv"), Path("data/employees.sample.csv")):
            if candidate.exists():
                db.import_employees_csv(candidate)
                break
    llm = GeminiClient(settings)
    mailer = Mailer(settings, db)
    tasks = TaskService(settings, db, llm, mailer)
    calendar = CalendarMeetService(settings, db, mailer)
    incoming = IncomingMailProcessor(
        settings, db, llm, mailer, task_service=tasks, calendar_service=calendar
    )

    api = FastAPI(title="Shreya - Omnitensors HR Email Assistant")

    @api.get("/")
    @api.get("/api/index")
    def root() -> dict[str, object]:
        return {
            "service": "Shreya - Omnitensors HR Email Assistant",
            "status": "ok",
            "health": "/health",
        }

    @api.get("/health")
    def health() -> dict[str, object]:
        logger.info("[HTTP] /health checked")
        return {
            "status": "ok",
            "dry_run": settings.dry_run,
            "model": settings.gemini_model,
            "timezone": settings.timezone,
            "active_employees": len(db.list_active_employees()),
        }

    @api.get("/logs")
    def logs(limit: int = 100) -> dict[str, object]:
        return {
            "logs": get_recent_logs(limit=limit),
            "recent_emails": db.get_short_term_memory(days=7, limit=25),
        }

    @api.api_route("/jobs/poll-mail", methods=["GET", "POST"])
    def trigger_poll_mail() -> dict[str, int]:
        return {"processed": incoming.poll_and_process()}

    @api.api_route("/jobs/morning-briefing", methods=["GET", "POST"])
    def trigger_morning_briefing() -> dict[str, int]:
        return {"sent": tasks.send_morning_briefings()}

    @api.api_route("/jobs/evening-summary", methods=["GET", "POST"])
    def trigger_evening_summary() -> dict[str, int | None]:
        return {"approval_id": tasks.prepare_evening_summary()}

    @api.api_route("/jobs/task-reminders", methods=["GET", "POST"])
    def trigger_task_reminders() -> dict[str, int]:
        return {"actions": tasks.run_task_reminders_and_followups()}

    @api.api_route("/jobs/event-reminders", methods=["GET", "POST"])
    def trigger_event_reminders() -> dict[str, int]:
        return {"sent": calendar.send_due_event_reminders()}

    @api.api_route("/jobs/scheduled-emails", methods=["GET", "POST"])
    def trigger_scheduled_emails() -> dict[str, int]:
        return {"sent": tasks.dispatch_scheduled_emails()}

    @api.api_route("/jobs/tick", methods=["GET", "POST"])
    def trigger_tick() -> dict[str, int]:
        """Single endpoint for cron: poll mail, dispatch scheduled emails, and send event reminders."""
        return {
            "emails_processed": incoming.poll_and_process(),
            "scheduled_sent": tasks.dispatch_scheduled_emails(),
            "event_reminders": calendar.send_due_event_reminders(),
        }

    @api.get("/hr/memory/{employee_email}")
    def hr_memory(employee_email: str) -> dict[str, object]:
        if not employee_email:
            raise HTTPException(status_code=400, detail="employee_email required")
        return {
            "employee_email": employee_email.lower(),
            "history": db.get_long_term_memory(employee_email=employee_email),
        }

    return api
