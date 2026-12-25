from __future__ import annotations

from pathlib import Path

from app.config import Settings
from app.db import Database
from app.llm import GeminiClient
from app.mailer import Mailer


def _make_test_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "EMAIL_ADDRESS": "shreya.omnitensors@gmail.com",
        "EMAIL_PASSWORD": "dummy-password",
        "HR_EMAIL": "hr@omnitensors.in",
        "GEMINI_API_KEY": "",
        "DRY_RUN": True,
        "DATABASE_PATH": str(tmp_path / "test.db"),
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_db_employee_csv_import(tmp_path: Path) -> None:
    csv_file = tmp_path / "employees.csv"
    csv_file.write_text(
        "name,email,active\n"
        "Aarav Sharma,aarav@omnitensors.in,true\n"
        "Former,former@omnitensors.in,false\n",
        encoding="utf-8",
    )
    db = Database(tmp_path / "test.db")
    count = db.import_employees_csv(csv_file)
    assert count == 2
    active = db.list_active_employees()
    assert len(active) == 1
    assert active[0]["email"] == "aarav@omnitensors.in"


def test_mailer_dry_run_idempotency_and_redirect(tmp_path: Path) -> None:
    settings = _make_test_settings(tmp_path, TEST_RECIPIENT="qa@omnitensors.in", DRY_RUN=True)
    db = Database(settings.db_file)
    mailer = Mailer(settings, db)

    msg_id_1 = mailer.send_email(
        to_email="aarav@omnitensors.in",
        subject="Morning Check-in",
        body="Hello Aarav!",
        idempotency_key="morning-aarav-2026-12-25",
    )
    assert msg_id_1 is not None

    # Duplicate idempotency key must never send twice
    msg_id_2 = mailer.send_email(
        to_email="aarav@omnitensors.in",
        subject="Morning Check-in",
        body="Hello Aarav!",
        idempotency_key="morning-aarav-2026-12-25",
    )
    assert msg_id_2 is None

    logs = db.get_short_term_memory(days=1)
    assert len(logs) == 1
    assert logs[0]["recipient"] == "qa@omnitensors.in"
    assert logs[0]["original_recipient"] == "aarav@omnitensors.in"
    assert logs[0]["status"] == "dry_run"
    assert "[TEST -> aarav@omnitensors.in]" in logs[0]["subject"]


def test_llm_fallback_templates(tmp_path: Path) -> None:
    settings = _make_test_settings(tmp_path, GEMINI_API_KEY="")
    llm = GeminiClient(settings)

    res_sensitive = llm.analyze_incoming_email(
        sender="aarav@omnitensors.in",
        is_hr=False,
        subject="Salary discrepancy",
        body="Hi, my salary for this month seems incorrect.",
        active_tasks=[],
        recent_thread_messages=[],
        has_pending_hr_summary_approval=False,
    )
    assert res_sensitive["category"] == "sensitive"
    assert res_sensitive["escalate_to_hr"] is True
    assert res_sensitive["reply_needed"] is True

    res_silent = llm.analyze_incoming_email(
        sender="aarav@omnitensors.in",
        is_hr=False,
        subject="Re: Morning Check-in",
        body="Thanks!",
        active_tasks=[],
        recent_thread_messages=[],
        has_pending_hr_summary_approval=False,
    )
    assert res_silent["reply_needed"] is False
