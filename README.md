# Shreya — Omnitensors HR Email Assistant

Python 3.11+ HR email assistant powered by the `google-genai` SDK (`gemini-3.8-flash`), `APScheduler`, `SQLite`, Gmail SMTP/IMAP SSL, and Google Calendar + Meet REST APIs.

## Project Structure

```text
├── app/
│   ├── config.py          # Pydantic settings (.env, timezone, working days, DRY_RUN)
│   ├── db.py              # SQLite schema & queries (employees, tasks, events, memory, logs)
│   ├── llm.py             # Gemini client with prompt-injection guardrails & fixed templates
│   ├── mailer.py          # SMTP SSL (465) sender, idempotency, retries, TEST_RECIPIENT
│   ├── incoming.py        # IMAP SSL (993) poller, SPF/DKIM/DMARC checks, max 3 replies/thread/day
│   ├── tasks.py           # 9 AM briefing, 6 PM HR-approved summary, reminders, appreciation
│   ├── calendar_meet.py   # Google Calendar + Meet API (accessType=OPEN, 2h reminders)
│   ├── scheduler.py       # APScheduler jobs in Asia/Kolkata (Mon–Fri configurable)
│   ├── web.py             # Optional FastAPI health & manual job routes
│   └── salary/            # On hold — modular placeholder for future salary features
├── data/
│   └── employees.sample.csv
├── tests/
├── main.py                # CLI & scheduler entrypoint
├── requirements.txt
└── .env.example
```

## Setup

1. **Create virtual environment & install dependencies**
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux/macOS:
   source .venv/bin/activate

   pip install -r requirements.txt
   ```

2. **Configure `.env`**
   ```bash
   cp .env.example .env
   ```
   Fill in `EMAIL_PASSWORD`, `GEMINI_API_KEY`, `BLOG_URL`, and optionally `TEST_RECIPIENT`. Keep `DRY_RUN=true` until you are ready to send real emails.

3. **Import Employees**
   ```bash
   python main.py --import-csv data/employees.sample.csv
   ```

## Gmail App Password Setup

1. Sign in to the assistant Google account (`shreya.omnitensors@gmail.com`).
2. Enable **2-Step Verification** in **Google Account → Security**.
3. Go to **Google Account → Security → App passwords**.
4. Create a new app password (select **Mail** / **Other**, name it `Shreya HR Assistant`).
5. Copy the 16-character password into `EMAIL_PASSWORD` in `.env`.
6. Ensure IMAP is enabled in Gmail (**Settings → Forwarding and POP/IMAP → Enable IMAP**).

## Google OAuth Setup (Calendar & Meet)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and select/create your project.
2. Enable **Google Calendar API** and **Google Meet REST API**.
3. Configure the **OAuth consent screen** (External or Internal) and add `shreya.omnitensors@gmail.com` as a Test User if External.
4. Add scopes:
   - `https://www.googleapis.com/auth/calendar`
   - `https://www.googleapis.com/auth/meetings.space.created`
5. Create **OAuth 2.0 Client ID** (Application type: **Desktop app**), download the JSON, and save it as `credentials.json` in the project root.
6. On first Calendar/Meet call, a browser window will prompt you to sign in as `shreya.omnitensors@gmail.com` and save `token.json`.

> **Note:** On personal `@gmail.com` accounts, Google Meet may restrict `accessType = OPEN`. If rejected by the Meet API, Shreya automatically alerts `hr@omnitensors.in`.

## Running & Testing

- **Run unit tests:**
  ```bash
  pytest -v
  ```
- **Run live connectivity self-check (Gemini, SMTP SSL, IMAP SSL):**
  ```bash
  python main.py --check
  ```
- **Start the assistant (APScheduler):**
  ```bash
  python main.py
  ```
- **Start with optional FastAPI health/trigger routes:**
  ```bash
  python main.py --serve-api
  ```
