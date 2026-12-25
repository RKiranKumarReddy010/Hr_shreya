from __future__ import annotations

import logging
import re
import sys
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

_MEMORY_LOGS: deque[str] = deque(maxlen=300)


class MemoryBufferHandler(logging.Handler):
    """Keeps recent formatted log lines in memory for /logs inspection."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _MEMORY_LOGS.append(self.format(record))
        except Exception:
            pass


def get_recent_logs(limit: int = 100, log_file: str | Path | None = None) -> list[str]:
    if _MEMORY_LOGS:
        return list(_MEMORY_LOGS)[-limit:]
    for candidate in ([log_file] if log_file else []) + ["/tmp/shreya.log", "logs/shreya.log"]:
        if not candidate:
            continue
        p = Path(candidate)
        if p.exists():
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                return lines[-limit:]
            except OSError:
                pass
    return []


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts sensitive credentials, API keys, and tokens."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= 4]
        self._patterns = [
            re.compile(r"(AIza[0-9A-Za-z\-_]{20,})"),
            re.compile(r"(AQ\.[0-9A-Za-z\-_]{10,})"),
            re.compile(r"(Bearer\s+[0-9A-Za-z\-._~+/]+=*)", re.IGNORECASE),
        ]

    def add_secret(self, secret: str) -> None:
        if secret and len(secret) >= 4 and secret not in self._secrets:
            self._secrets.append(secret)

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        for pattern in self._patterns:
            text = pattern.sub("[REDACTED]", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._redact(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: self._redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def setup_logging(
    secrets: Iterable[str] = (),
    level: int = logging.INFO,
    log_file: str | Path = "logs/shreya.log",
) -> logging.Logger:
    """Configure stdout + rotating file + memory-buffer logging with secret redaction."""
    root = logging.getLogger()
    root.setLevel(level)
    redactor = SecretRedactingFilter(secrets)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if not getattr(root, "_shreya_configured", False):
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(redactor)
        root.addHandler(stream_handler)

        mem_handler = MemoryBufferHandler()
        mem_handler.setFormatter(formatter)
        mem_handler.addFilter(redactor)
        root.addHandler(mem_handler)

        try:
            log_path = Path(log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
            )
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            root.addHandler(file_handler)
        except OSError:
            pass

        root._shreya_configured = True  # type: ignore[attr-defined]
    else:
        for handler in root.handlers:
            handler.addFilter(redactor)

    return logging.getLogger("shreya")
