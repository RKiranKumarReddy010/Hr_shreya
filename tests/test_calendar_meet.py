from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.calendar_meet import CalendarMeetService
from app.config import Settings
from app.db import Database
from app.mailer import Mailer


def test_schedule_reschedule_cancel_and_reminders(tmp_path: Path) -> None:
    tz = ZoneInfo("Asia/Kolkata")
    now = datetime.now(tz)
    settings = Settings(
        EMAIL_ADDRESS="shreya.omnitensors@gmail.com",
        EMAIL_PASSWORD="dummy",
        HR_EMAIL="hr@omnitensors.in",
        DRY_RUN=True,
        DATABASE_PATH=str(tmp_path / "test.db"),
    )
    db = Database(settings.db_file)
    mailer = Mailer(settings, db)
    cal = CalendarMeetService(settings, db, mailer)

    # 1. Missing fields -> asks for clarification
    clarify = cal.handle_meeting_intent(
        sender="aarav@omnitensors.in",
        is_hr=False,
        intent={"action": "schedule", "title": "Design Sync"},
    )
    assert "clarify" in clarify.lower()

    # 2. Schedule within 1 hour -> immediate reminder sent
    start_soon = now + timedelta(minutes=45)
    res = cal.schedule_event(
        title="Urgent Sync",
        start_time=start_soon,
        duration_minutes=30,
        attendees=["aarav@omnitensors.in", "priya@omnitensors.in"],
        organizer_email="aarav@omnitensors.in",
    )
    ev_id = res["google_event_id"]
    ev = db.get_event_by_google_id(ev_id)
    assert ev is not None
    assert ev["reminder_sent_at"] is not None

    # 3. Non-organizer / non-HR cannot reschedule or cancel
    ok, msg = cal.reschedule_event(
        google_event_id=ev_id,
        new_start_time=now + timedelta(hours=5),
        duration_minutes=30,
        requester_email="priya@omnitensors.in",
        is_hr=False,
    )
    assert ok is False
    assert "organizer or HR" in msg

    # 4. Organizer can reschedule; HR can cancel
    ok2, _ = cal.reschedule_event(
        google_event_id=ev_id,
        new_start_time=now + timedelta(hours=5),
        duration_minutes=45,
        requester_email="aarav@omnitensors.in",
        is_hr=False,
    )
    assert ok2 is True

    ok3, _ = cal.cancel_event(
        google_event_id=ev_id,
        requester_email="hr@omnitensors.in",
        is_hr=True,
    )
    assert ok3 is True
    assert db.get_event_by_google_id(ev_id)["status"] == "cancelled"
