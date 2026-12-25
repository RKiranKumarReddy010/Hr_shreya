from __future__ import annotations

import logging
from datetime import datetime
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.calendar_meet import CalendarMeetService
from app.config import Settings
from app.incoming import IncomingMailProcessor
from app.tasks import TaskService

logger = logging.getLogger("shreya.scheduler")


def create_scheduler(
    settings: Settings,
    incoming: IncomingMailProcessor,
    tasks: TaskService,
    calendar: CalendarMeetService,
) -> BackgroundScheduler:
    """Configure APScheduler jobs in Asia/Kolkata on configurable working days."""
    scheduler = BackgroundScheduler(timezone=settings.tz)
    work_days = settings.working_days_cron

    # 9:00 AM working days: morning briefing
    scheduler.add_job(
        tasks.send_morning_briefings,
        trigger=CronTrigger(day_of_week=work_days, hour=9, minute=0, timezone=settings.tz),
        id="morning_briefing",
        replace_existing=True,
    )

    # 6:05 PM working days: prepare evening summary & request HR approval
    scheduler.add_job(
        tasks.prepare_evening_summary,
        trigger=CronTrigger(day_of_week=work_days, hour=18, minute=5, timezone=settings.tz),
        id="evening_summary_approval",
        replace_existing=True,
    )

    # Task deadline reminders & short-term/long-term follow-ups (10:00 AM working days)
    scheduler.add_job(
        tasks.run_task_reminders_and_followups,
        trigger=CronTrigger(day_of_week=work_days, hour=10, minute=0, timezone=settings.tz),
        id="task_reminders_followups",
        replace_existing=True,
    )

    # Incoming mail check every 30 seconds (runs immediately on startup for ASAP replies)
    scheduler.add_job(
        incoming.poll_and_process,
        trigger=IntervalTrigger(seconds=30, timezone=settings.tz),
        next_run_time=datetime.now(settings.tz),
        id="incoming_mail_poll",
        replace_existing=True,
        max_instances=1,
    )

    # Dispatch scheduled emails every 1 minute
    scheduler.add_job(
        tasks.dispatch_scheduled_emails,
        trigger=IntervalTrigger(minutes=1, timezone=settings.tz),
        id="scheduled_emails_dispatch",
        replace_existing=True,
        max_instances=1,
    )

    # Event 2-hour reminders check every 5 minutes
    scheduler.add_job(
        calendar.send_due_event_reminders,
        trigger=IntervalTrigger(minutes=5, timezone=settings.tz),
        id="event_reminders",
        replace_existing=True,
        max_instances=1,
    )

    logger.info(
        "Scheduler configured (tz=%s, working_days=%s)",
        settings.timezone,
        work_days,
    )
    return scheduler
