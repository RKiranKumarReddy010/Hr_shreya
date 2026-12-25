from __future__ import annotations

import argparse
import imaplib
import logging
import os
import smtplib
import threading
import time

from app.calendar_meet import CalendarMeetService
from app.config import get_settings
from app.db import Database
from app.incoming import IncomingMailProcessor
from app.llm import GeminiClient
from app.logging_utils import setup_logging
from app.mailer import Mailer
from app.scheduler import create_scheduler
from app.tasks import TaskService
from app.web import create_app


_settings = get_settings()
_log_path = "/tmp/shreya.log" if os.environ.get("VERCEL") else "logs/shreya.log"
setup_logging(secrets=_settings.secret_values(), log_file=_log_path)
app = create_app()


def build_services():
    settings = get_settings()
    setup_logging(secrets=settings.secret_values())
    db = Database(settings.db_file, tz_name=settings.timezone)
    llm = GeminiClient(settings)
    mailer = Mailer(settings, db)
    tasks = TaskService(settings, db, llm, mailer)
    calendar = CalendarMeetService(settings, db, mailer)
    incoming = IncomingMailProcessor(
        settings, db, llm, mailer, task_service=tasks, calendar_service=calendar
    )
    return settings, db, llm, mailer, tasks, calendar, incoming


def run_self_check() -> int:
    """Verify Gemini API, SMTP SSL login, and IMAP SSL login."""
    settings, db, llm, mailer, _, _, _ = build_services()
    logger = logging.getLogger("shreya.check")

    ok_gemini, msg_gemini = llm.health_check()
    logger.info("Gemini (%s) health: %s (%s)", settings.gemini_model, ok_gemini, msg_gemini)

    ok_smtp = False
    try:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15) as s:
            s.login(settings.email_address, settings.email_password)
            ok_smtp = True
        logger.info("SMTP SSL (%s:%s) login: OK", settings.smtp_host, settings.smtp_port)
    except Exception as exc:
        logger.error("SMTP SSL login failed: %s", exc)

    ok_imap = False
    try:
        with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as i:
            i.login(settings.email_address, settings.email_password)
            ok_imap = True
        logger.info("IMAP SSL (%s:%s) login: OK", settings.imap_host, settings.imap_port)
    except Exception as exc:
        logger.error("IMAP SSL login failed: %s", exc)

    if settings.test_recipient:
        mailer.send_email(
            to_email=settings.hr_email,
            subject="Shreya Self-Check Test Email",
            body="This is a step-by-step verification email from Shreya.",
            idempotency_key=f"selfcheck:{int(time.time() // 60)}",
        )

    return 0 if (ok_gemini and ok_smtp and ok_imap) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Shreya — Omnitensors HR Email Assistant")
    parser.add_argument("--import-csv", type=str, help="Import employees from CSV path")
    parser.add_argument("--check", action="store_true", help="Run Gemini, SMTP, and IMAP connectivity check")
    parser.add_argument("--serve-api", action="store_true", help="Also run FastAPI server on port 8000")
    args = parser.parse_args()

    settings, db, llm, mailer, tasks, calendar, incoming = build_services()
    logger = logging.getLogger("shreya.main")

    if args.import_csv:
        count = db.import_employees_csv(args.import_csv)
        logger.info("Imported %d employee(s) from %s", count, args.import_csv)
        return

    if args.check:
        raise SystemExit(run_self_check())

    scheduler = create_scheduler(settings, incoming, tasks, calendar)
    scheduler.start()
    stop_event = threading.Event()
    idle_thread = threading.Thread(
        target=incoming.watch_inbox_idle,
        kwargs={"stop_event": stop_event},
        daemon=True,
        name="imap-idle-listener",
    )
    idle_thread.start()
    logger.info(
        "Shreya started with IMAP IDLE real-time listener (DRY_RUN=%s, model=%s).",
        settings.dry_run,
        settings.gemini_model,
    )

    try:
        if args.serve_api:
            import uvicorn
            from app.web import create_app

            uvicorn.run(create_app(), host="0.0.0.0", port=8000)
        else:
            while True:
                time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down scheduler and IMAP IDLE listener...")
        stop_event.set()
        scheduler.shutdown()


if __name__ == "__main__":
    main()
