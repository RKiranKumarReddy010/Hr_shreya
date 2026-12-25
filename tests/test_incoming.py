from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from app.config import Settings
from app.db import Database
from app.incoming import IncomingMailProcessor, check_email_auth_passed
from app.llm import GeminiClient
from app.mailer import Mailer


def _setup_processor(tmp_path: Path):
    settings = Settings(
        EMAIL_ADDRESS="shreya.omnitensors@gmail.com",
        EMAIL_PASSWORD="dummy",
        HR_EMAIL="hr@omnitensors.in",
        GEMINI_API_KEY="",
        DRY_RUN=True,
        DATABASE_PATH=str(tmp_path / "test.db"),
    )
    db = Database(settings.db_file)
    db.upsert_employee("Aarav Sharma", "aarav@omnitensors.in", active=True)
    db.upsert_employee("Inactive User", "inactive@omnitensors.in", active=False)
    llm = GeminiClient(settings)
    mailer = Mailer(settings, db)
    proc = IncomingMailProcessor(settings, db, llm, mailer)
    return settings, db, proc


def _make_email(
    sender: str,
    subject: str,
    body: str,
    *,
    message_id: str = "<msg1@omnitensors.in>",
    auth: str = "mx.google.com; spf=pass; dkim=pass; dmarc=pass",
    extra_headers: dict[str, str] | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "shreya.omnitensors@gmail.com"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    if auth:
        msg["Authentication-Results"] = auth
    for k, v in (extra_headers or {}).items():
        msg[k] = v
    msg.set_content(body)
    return msg


def test_auth_check_requires_spf_dkim_dmarc() -> None:
    msg_ok = _make_email("aarav@omnitensors.in", "Hi", "Hello")
    ok, _ = check_email_auth_passed(msg_ok)
    assert ok is True

    msg_bestguess = _make_email(
        "aarav@omnitensors.in",
        "Hi",
        "Hello",
        auth="mx.google.com; spf=pass; dkim=pass; dmarc=bestguesspass",
    )
    ok_bg, _ = check_email_auth_passed(msg_bestguess)
    assert ok_bg is True

    msg_fail = _make_email(
        "aarav@omnitensors.in",
        "Hi",
        "Hello",
        auth="mx.google.com; spf=fail; dkim=pass; dmarc=pass",
    )
    ok2, reason = check_email_auth_passed(msg_fail)
    assert ok2 is False
    assert "spf" in reason


def test_ignore_inactive_and_unauthenticated(tmp_path: Path) -> None:
    _, _, proc = _setup_processor(tmp_path)

    inactive_msg = _make_email("inactive@omnitensors.in", "Hi", "Help", message_id="<m1@x>")
    assert proc.process_message(inactive_msg) is False

    bad_auth = _make_email("aarav@omnitensors.in", "Hi", "Help", message_id="<m2@x>", auth="")
    assert proc.process_message(bad_auth) is False


def test_sensitive_escalates_and_replies_max_3_per_day(tmp_path: Path) -> None:
    _, db, proc = _setup_processor(tmp_path)

    for i in range(4):
        msg = _make_email(
            "aarav@omnitensors.in",
            "Salary question",
            f"Question {i} about my salary.",
            message_id=f"<sal-{i}@omnitensors.in>",
            extra_headers={"References": "<thread-root@omnitensors.in>"},
        )
        assert proc.process_message(msg) is True

    # Max 3 automatic replies per thread per day
    assert db.get_thread_reply_count_today("<thread-root@omnitensors.in>") == 3
    ltm = db.get_long_term_memory("aarav@omnitensors.in")
    assert len(ltm) == 4


def test_hr_blog_url_broadcast_to_everyone(tmp_path: Path) -> None:
    from app.tasks import TaskService

    settings, db, proc = _setup_processor(tmp_path)
    proc.task_service = TaskService(settings, db, proc.llm, proc.mailer)

    msg = _make_email(
        "hr@omnitensors.in",
        "Today's blog",
        "Please mail everyone this blog: https://omnitensors.in/blog/ai-agents",
        message_id="<blog-1@omnitensors.in>",
    )
    assert proc.process_message(msg) is True
    assert db.get_state("blog_url") == "https://omnitensors.in/blog/ai-agents"
    sent_logs = [m for m in db.get_short_term_memory(days=1) if m["direction"] == "sent"]
    recipients = {m["original_recipient"] for m in sent_logs}
    assert "aarav@omnitensors.in" in recipients
    assert "hr@omnitensors.in" in recipients


def test_hr_instructs_shreya_to_send_intro_email(tmp_path: Path) -> None:
    _, db, proc = _setup_processor(tmp_path)

    msg = _make_email(
        "hr@omnitensors.in",
        "Intro email",
        "Please send mail to Aarav regarding your introduction.",
        message_id="<hr-intro-1@omnitensors.in>",
    )
    assert proc.process_message(msg) is True
    sent_logs = [m for m in db.get_short_term_memory(days=1) if m["direction"] == "sent"]
    recipients = {m["original_recipient"] for m in sent_logs}
    assert "aarav@omnitensors.in" in recipients
    assert "hr@omnitensors.in" in recipients


def test_user_can_set_personal_rule_and_scheduled_email_dispatches(tmp_path: Path) -> None:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from app.tasks import TaskService

    settings, db, proc = _setup_processor(tmp_path)
    tasks = TaskService(settings, db, proc.llm, proc.mailer)

    # 1. User sets a personal rule ("call me boss")
    rule_msg = _make_email(
        "aarav@omnitensors.in",
        "Preference",
        "Please call me boss from now on.",
        message_id="<rule-1@omnitensors.in>",
    )
    assert proc.process_message(rule_msg) is True
    rules = db.get_effective_rules("aarav@omnitensors.in")
    assert any("boss" in r["rule_text"].lower() for r in rules)

    # 2. Scheduled email dispatches when due
    past_iso = (datetime.now(ZoneInfo("Asia/Kolkata")) - timedelta(minutes=1)).isoformat()
    sid = db.schedule_email(
        recipient="aarav@omnitensors.in",
        subject="Scheduled Check-in",
        body="Hello boss!",
        send_at=past_iso,
        created_by="hr@omnitensors.in",
    )
    assert tasks.dispatch_scheduled_emails() == 1
    assert db.get_due_scheduled_emails(datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()) == []
    assert sid > 0


def test_extract_text_content_from_gemini_blocks() -> None:
    from app.agent.graph import extract_text_content

    blocks = [
        {"type": "text", "text": "Hello Boss!", "extras": {"signature": "abc123"}},
        {"type": "text", "text": "I have scheduled that for you."},
    ]
    assert extract_text_content(blocks) == "Hello Boss!\nI have scheduled that for you."
    assert extract_text_content("Plain text") == "Plain text"
