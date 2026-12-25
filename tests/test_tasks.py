from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import Settings
from app.db import Database
from app.llm import GeminiClient
from app.mailer import Mailer
from app.tasks import TaskService


def test_morning_briefing_and_evening_hr_approval(tmp_path: Path) -> None:
    tz = ZoneInfo("Asia/Kolkata")
    now = datetime.now(tz)
    settings = Settings(
        EMAIL_ADDRESS="shreya.omnitensors@gmail.com",
        EMAIL_PASSWORD="dummy",
        HR_EMAIL="hr@omnitensors.in",
        GEMINI_API_KEY="",
        DRY_RUN=True,
        BLOG_URL="https://omnitensors.in/blog",
        DATABASE_PATH=str(tmp_path / "test.db"),
    )
    db = Database(settings.db_file)
    db.upsert_employee("Priya Nair", "priya@omnitensors.in", active=True)
    db.create_task(
        owner_email="priya@omnitensors.in",
        title="Prepare onboarding deck",
        deadline=(now + timedelta(hours=3)).isoformat(),
        task_type="short_term",
    )
    db.create_task(
        owner_email="priya@omnitensors.in",
        title="Overdue policy review",
        deadline=(now - timedelta(days=1)).isoformat(),
        task_type="short_term",
    )

    llm = GeminiClient(settings)
    mailer = Mailer(settings, db)
    svc = TaskService(settings, db, llm, mailer)

    sent = svc.send_morning_briefings()
    assert sent == 1
    # Running again same day must not send twice
    assert svc.send_morning_briefings() == 0

    approval_id = svc.prepare_evening_summary()
    assert approval_id is not None
    pending = db.get_latest_pending_approval("evening_summary")
    assert pending is not None

    broadcast_count = svc.broadcast_evening_summary(
        "Great day team! Read: https://omnitensors.in/blog",
        approval_id=approval_id,
    )
    assert broadcast_count == 1
