from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import Settings
from app.db import Database
from app.mailer import Mailer

logger = logging.getLogger("shreya.calendar")

SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/meetings.space.created",
]


class CalendarMeetService:
    """Google Calendar API + Meet REST API integration with OAuth and 2-hour reminders."""

    def __init__(self, settings: Settings, db: Database, mailer: Mailer) -> None:
        self.settings = settings
        self.db = db
        self.mailer = mailer

    def _now(self) -> datetime:
        return datetime.now(self.settings.tz)

    def get_credentials(self) -> Any:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow

        token_path = Path(self.settings.google_oauth_token_file)
        secrets_path = Path(self.settings.google_oauth_client_secrets)
        creds: Credentials | None = None

        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                token_path.write_text(creds.to_json(), encoding="utf-8")
                return creds
            except Exception as exc:
                logger.warning("Failed to refresh Google OAuth token: %s", exc)
                creds = None

        if creds and creds.valid:
            return creds

        if not secrets_path.exists():
            logger.warning("Google OAuth client secrets not found at %s", secrets_path)
            return None

        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)
        creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")
        return creds

    def _build_clients(self) -> tuple[Any, Any] | tuple[None, None]:
        from googleapiclient.discovery import build

        creds = self.get_credentials()
        if not creds:
            return None, None
        cal = build("calendar", "v3", credentials=creds, cache_discovery=False)
        meet = build("meet", "v2", credentials=creds, cache_discovery=False)
        return cal, meet

    def _try_set_meet_open(self, meet_client: Any, space_name: str) -> tuple[bool, str]:
        """Set Meet space accessType=OPEN via Meet REST API v2. Returns (ok, reason)."""
        from googleapiclient.errors import HttpError

        if not space_name:
            return False, "Missing Meet space name"
        try:
            meet_client.spaces().patch(
                name=space_name,
                updateMask="config.accessType",
                body={"config": {"accessType": "OPEN"}},
            ).execute()
            return True, "OPEN"
        except HttpError as exc:
            reason = f"Meet API rejected accessType=OPEN ({exc.resp.status})"
            logger.warning("%s: %s", reason, exc)
            return False, reason
        except Exception as exc:
            reason = f"Failed to set accessType=OPEN: {exc}"
            logger.warning(reason)
            return False, reason

    def schedule_event(
        self,
        *,
        title: str,
        start_time: datetime,
        duration_minutes: int,
        attendees: list[str],
        organizer_email: str,
    ) -> dict[str, Any]:
        """Create a Google Calendar event with a Meet link, set accessType=OPEN, and store in DB."""
        end_time = start_time + timedelta(minutes=duration_minutes)
        attendee_list = sorted({a.strip().lower() for a in attendees if a.strip()})

        if self.settings.dry_run:
            fake_id = f"dryrun-{int(start_time.timestamp())}"
            meet_link = f"https://meet.google.com/dry-run-{fake_id[-4:]}"
            self.db.upsert_event(
                google_event_id=fake_id,
                title=title,
                start_time=start_time.isoformat(),
                end_time=end_time.isoformat(),
                attendees=attendee_list,
                meet_link=meet_link,
                meet_space_name="spaces/dry-run",
                access_type="OPEN",
                organizer_email=organizer_email,
            )
            self._maybe_send_immediate_reminder(
                google_event_id=fake_id,
                title=title,
                start_time=start_time,
                attendees=attendee_list,
                meet_link=meet_link,
            )
            return {
                "google_event_id": fake_id,
                "meet_link": meet_link,
                "access_type": "OPEN",
                "dry_run": True,
            }

        cal_client, meet_client = self._build_clients()
        if not cal_client or not meet_client:
            raise RuntimeError("Google Calendar/Meet OAuth is not configured.")

        meet_space_name = ""
        meet_link = ""
        access_type = "TRUSTED"

        # Create Meet space first so we can explicitly set accessType=OPEN
        try:
            space = meet_client.spaces().create(
                body={"config": {"accessType": "OPEN"}}
            ).execute()
            meet_space_name = space.get("name", "")
            meet_link = space.get("meetingUri", "")
            access_type = (space.get("config") or {}).get("accessType", "OPEN")
        except Exception as exc:
            logger.warning("Direct Meet space creation with OPEN failed (%s); falling back to Calendar conferenceData.", exc)
            self.mailer.alert_hr(
                "Google Meet OPEN Access Unavailable",
                f"Could not set accessType=OPEN on Meet for '{title}' ({exc}). "
                "This Gmail/Workspace account may restrict OPEN meetings.",
                idempotency_key=f"meet-open-warn:{title}:{start_time.isoformat()}",
            )

        event_body: dict[str, Any] = {
            "summary": title,
            "start": {"dateTime": start_time.isoformat(), "timeZone": self.settings.timezone},
            "end": {"dateTime": end_time.isoformat(), "timeZone": self.settings.timezone},
            "attendees": [{"email": email} for email in attendee_list],
        }
        if meet_link:
            event_body["location"] = meet_link
            event_body["description"] = f"Google Meet link: {meet_link}"
        else:
            event_body["conferenceData"] = {
                "createRequest": {
                    "requestId": f"shreya-{int(self._now().timestamp())}",
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            }

        created = (
            cal_client.events()
            .insert(
                calendarId="primary",
                body=event_body,
                conferenceDataVersion=1,
                sendUpdates="all",
            )
            .execute()
        )
        google_event_id = created["id"]
        if not meet_link:
            meet_link = created.get("hangoutLink", "")
            conf = created.get("conferenceData") or {}
            conf_id = conf.get("conferenceId", "")
            if conf_id and meet_client:
                ok, reason = self._try_set_meet_open(meet_client, f"spaces/{conf_id}")
                if ok:
                    access_type = "OPEN"
                else:
                    self.mailer.alert_hr(
                        "Google Meet OPEN Access Unavailable",
                        f"Event '{title}' was created ({meet_link}), but accessType=OPEN could not be set: {reason}",
                        idempotency_key=f"meet-open-warn:{google_event_id}",
                    )

        self.db.upsert_event(
            google_event_id=google_event_id,
            title=title,
            start_time=start_time.isoformat(),
            end_time=end_time.isoformat(),
            attendees=attendee_list,
            meet_link=meet_link,
            meet_space_name=meet_space_name,
            access_type=access_type,
            organizer_email=organizer_email,
        )
        self._maybe_send_immediate_reminder(
            google_event_id=google_event_id,
            title=title,
            start_time=start_time,
            attendees=attendee_list,
            meet_link=meet_link,
        )
        return {
            "google_event_id": google_event_id,
            "meet_link": meet_link,
            "access_type": access_type,
        }

    def reschedule_event(
        self,
        *,
        google_event_id: str,
        new_start_time: datetime,
        duration_minutes: int,
        requester_email: str,
        is_hr: bool,
    ) -> tuple[bool, str]:
        """Only the organizer or HR can reschedule; resets reminder_sent_at."""
        ev = self.db.get_event_by_google_id(google_event_id)
        if not ev or ev["status"] == "cancelled":
            return False, "Event not found or already cancelled."
        if not (is_hr or requester_email.strip().lower() == ev["organizer_email"].lower()):
            return False, "Only the meeting organizer or HR can reschedule this event."

        new_end = new_start_time + timedelta(minutes=duration_minutes)
        attendees = json.loads(ev.get("attendees_json") or "[]")

        if not self.settings.dry_run:
            cal_client, _ = self._build_clients()
            if cal_client:
                cal_client.events().patch(
                    calendarId="primary",
                    eventId=google_event_id,
                    sendUpdates="all",
                    body={
                        "start": {"dateTime": new_start_time.isoformat(), "timeZone": self.settings.timezone},
                        "end": {"dateTime": new_end.isoformat(), "timeZone": self.settings.timezone},
                    },
                ).execute()

        self.db.upsert_event(
            google_event_id=google_event_id,
            title=ev["title"],
            start_time=new_start_time.isoformat(),
            end_time=new_end.isoformat(),
            attendees=attendees,
            meet_link=ev["meet_link"],
            meet_space_name=ev["meet_space_name"],
            access_type=ev["access_type"],
            organizer_email=ev["organizer_email"],
        )
        self._maybe_send_immediate_reminder(
            google_event_id=google_event_id,
            title=ev["title"],
            start_time=new_start_time,
            attendees=attendees,
            meet_link=ev["meet_link"],
        )
        return True, f"Rescheduled '{ev['title']}' to {new_start_time.strftime('%Y-%m-%d %I:%M %p %Z')}."

    def cancel_event(
        self,
        *,
        google_event_id: str,
        requester_email: str,
        is_hr: bool,
    ) -> tuple[bool, str]:
        """Only the organizer or HR can cancel."""
        ev = self.db.get_event_by_google_id(google_event_id)
        if not ev or ev["status"] == "cancelled":
            return False, "Event not found or already cancelled."
        if not (is_hr or requester_email.strip().lower() == ev["organizer_email"].lower()):
            return False, "Only the meeting organizer or HR can cancel this event."

        if not self.settings.dry_run:
            cal_client, _ = self._build_clients()
            if cal_client:
                cal_client.events().delete(
                    calendarId="primary",
                    eventId=google_event_id,
                    sendUpdates="all",
                ).execute()

        self.db.cancel_event(google_event_id)
        return True, f"Cancelled '{ev['title']}'."

    def _maybe_send_immediate_reminder(
        self,
        *,
        google_event_id: str,
        title: str,
        start_time: datetime,
        attendees: list[str],
        meet_link: str,
    ) -> None:
        now = self._now()
        delta = start_time - now
        if timedelta(0) <= delta <= timedelta(hours=2):
            ev = self.db.get_event_by_google_id(google_event_id)
            if ev:
                self._send_reminder_emails(ev)

    def _send_reminder_emails(self, ev: dict[str, Any]) -> None:
        attendees = json.loads(ev.get("attendees_json") or "[]")
        start_dt = datetime.fromisoformat(ev["start_time"]).astimezone(self.settings.tz)
        meet_line = f"Google Meet Link: {ev['meet_link']}\n" if ev.get("meet_link") else ""
        for attendee in attendees:
            self.mailer.send_email(
                to_email=attendee,
                subject=f"Meeting Reminder: {ev['title']} at {start_dt.strftime('%I:%M %p')}",
                body=(
                    f"Hi,\n\nReminder: '{ev['title']}' starts at {start_dt.strftime('%Y-%m-%d %I:%M %p %Z')}.\n"
                    f"{meet_line}\n— Shreya, Omnitensors HR Assistant"
                ),
                idempotency_key=f"event-rem:{ev['google_event_id']}:{ev['start_time']}:{attendee}",
            )
        self.db.mark_event_reminded(int(ev["id"]))

    def send_due_event_reminders(self) -> int:
        """Send 2-hour-before reminders for all scheduled events."""
        now = self._now()
        sent = 0
        for ev in self.db.list_scheduled_events():
            if ev.get("reminder_sent_at"):
                continue
            start_dt = datetime.fromisoformat(ev["start_time"])
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=self.settings.tz)
            delta = start_dt.astimezone(self.settings.tz) - now
            if timedelta(0) <= delta <= timedelta(hours=2):
                self._send_reminder_emails(ev)
                sent += 1
        return sent

    def handle_meeting_intent(
        self,
        *,
        sender: str,
        is_hr: bool,
        intent: dict[str, Any],
    ) -> str:
        """Process a meeting schedule/reschedule/cancel intent from Gemini."""
        action = intent.get("action")
        missing = intent.get("missing_fields") or []
        if action == "schedule":
            date_str = (intent.get("date") or "").strip()
            time_str = (intent.get("time") or "").strip()
            duration = int(intent.get("duration_minutes") or 0)
            attendees = intent.get("attendees") or []
            title = (intent.get("title") or "Omnitensors Sync").strip()

            needed = list(missing)
            if not date_str and "date" not in needed:
                needed.append("date")
            if not time_str and "time" not in needed:
                needed.append("time")
            if duration <= 0 and "duration" not in needed:
                needed.append("duration")
            if not attendees and "attendees" not in needed:
                needed.append("attendees")

            if needed:
                return (
                    "I'd be happy to schedule that meeting! Could you please clarify: "
                    + ", ".join(needed)
                    + "?"
                )

            try:
                start_dt = datetime.fromisoformat(f"{date_str}T{time_str}").replace(
                    tzinfo=self.settings.tz
                )
            except ValueError:
                return (
                    "I couldn't parse the date/time. Please share it in YYYY-MM-DD and HH:MM (24h) format."
                )

            result = self.schedule_event(
                title=title,
                start_time=start_dt,
                duration_minutes=duration,
                attendees=attendees,
                organizer_email=sender,
            )
            return (
                f"Scheduled '{title}' for {start_dt.strftime('%Y-%m-%d %I:%M %p %Z')} "
                f"({duration} mins).\nGoogle Meet: {result['meet_link']}"
            )

        if action == "reschedule":
            event_id = (intent.get("event_id") or "").strip()
            date_str = (intent.get("date") or "").strip()
            time_str = (intent.get("time") or "").strip()
            duration = int(intent.get("duration_minutes") or 30)
            if not (event_id and date_str and time_str):
                return "To reschedule, please provide the event ID, new date (YYYY-MM-DD), and new time (HH:MM)."
            try:
                new_dt = datetime.fromisoformat(f"{date_str}T{time_str}").replace(
                    tzinfo=self.settings.tz
                )
            except ValueError:
                return "Please share the new date and time in YYYY-MM-DD and HH:MM format."
            _, msg = self.reschedule_event(
                google_event_id=event_id,
                new_start_time=new_dt,
                duration_minutes=duration,
                requester_email=sender,
                is_hr=is_hr,
            )
            return msg

        if action == "cancel":
            event_id = (intent.get("event_id") or "").strip()
            if not event_id:
                return "Please provide the event ID to cancel."
            _, msg = self.cancel_event(
                google_event_id=event_id,
                requester_email=sender,
                is_hr=is_hr,
            )
            return msg

        return ""
