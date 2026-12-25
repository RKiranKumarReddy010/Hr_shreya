from __future__ import annotations

import os
from pathlib import Path

from app.logging_utils import setup_logging
from app.config import get_settings
from app.web import create_app

settings = get_settings()
log_path = "/tmp/shreya.log" if os.environ.get("VERCEL") else "logs/shreya.log"
setup_logging(secrets=settings.secret_values(), log_file=log_path)

app = create_app()
