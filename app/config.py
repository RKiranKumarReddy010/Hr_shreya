from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DAY_NAME_MAP = {
    "MON": 0,
    "MONDAY": 0,
    "TUE": 1,
    "TUESDAY": 1,
    "WED": 2,
    "WEDNESDAY": 2,
    "THU": 3,
    "THURSDAY": 3,
    "FRI": 4,
    "FRIDAY": 4,
    "SAT": 5,
    "SATURDAY": 5,
    "SUN": 6,
    "SUNDAY": 6,
}


class Settings(BaseSettings):
    """Application settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    email_address: str = Field(default="shreya.omnitensors@gmail.com", alias="EMAIL_ADDRESS")
    email_password: str = Field(default="", alias="EMAIL_PASSWORD")
    hr_email: str = Field(default="hr@omnitensors.in", alias="HR_EMAIL")
    from_email: str = Field(default="hr@omnitensors.in", alias="FROM_EMAIL")
    from_name: str = Field(default="Shreya - Omnitensors HR", alias="FROM_NAME")
    admin_emails_raw: str = Field(default="kiran.kumar@omnitensors.in", alias="ADMIN_EMAILS")
    strict_dkim: bool = Field(default=False, alias="STRICT_DKIM")

    smtp_host: str = Field(default="smtp.gmail.com", alias="SMTP_HOST")
    smtp_port: int = Field(default=465, alias="SMTP_PORT")
    imap_host: str = Field(default="imap.gmail.com", alias="IMAP_HOST")
    imap_port: int = Field(default=993, alias="IMAP_PORT")

    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.8-flash", alias="GEMINI_MODEL")

    blog_url: str = Field(default="https://omnitensors.in/blog", alias="BLOG_URL")
    test_recipient: str = Field(default="", alias="TEST_RECIPIENT")
    dry_run: bool = Field(default=True, alias="DRY_RUN")

    timezone: str = Field(default="Asia/Kolkata", alias="TIMEZONE")
    working_days_raw: str = Field(default="0,1,2,3,4", alias="WORKING_DAYS")
    database_path: str = Field(default="data/shreya.db", alias="DATABASE_PATH")

    google_oauth_client_secrets: str = Field(
        default="credentials.json", alias="GOOGLE_OAUTH_CLIENT_SECRETS"
    )
    google_oauth_token_file: str = Field(
        default="token.json", alias="GOOGLE_OAUTH_TOKEN_FILE"
    )

    @field_validator("email_address", "hr_email", "test_recipient", mode="before")
    @classmethod
    def _strip_email(cls, value: str | None) -> str:
        return (value or "").strip()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def working_days(self) -> list[int]:
        days: list[int] = []
        for token in self.working_days_raw.split(","):
            t = token.strip().upper()
            if not t:
                continue
            if t.isdigit():
                idx = int(t)
                if 0 <= idx <= 6 and idx not in days:
                    days.append(idx)
            elif t in DAY_NAME_MAP:
                idx = DAY_NAME_MAP[t]
                if idx not in days:
                    days.append(idx)
        return days or [0, 1, 2, 3, 4]

    @property
    def working_days_cron(self) -> str:
        """Return APScheduler day_of_week string (e.g. '0,1,2,3,4')."""
        return ",".join(str(d) for d in self.working_days)

    @property
    def db_file(self) -> Path:
        if os.environ.get("VERCEL") and self.database_path == "data/shreya.db":
            return Path("/tmp/shreya.db")
        return Path(self.database_path)

    def secret_values(self) -> list[str]:
        return [s for s in (self.email_password, self.gemini_api_key) if s]

    @property
    def admin_emails(self) -> set[str]:
        return {
            e.strip().lower()
            for e in self.admin_emails_raw.split(",")
            if e.strip()
        }

    def is_privileged(self, email: str) -> bool:
        norm = (email or "").strip().lower()
        return norm == self.hr_email.lower() or norm in self.admin_emails


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
