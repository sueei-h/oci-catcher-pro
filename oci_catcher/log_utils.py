"""Rotating file + console logging with secret redaction and in-memory ring buffer."""

from __future__ import annotations

import collections
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys
from typing import Deque, List, Optional

from oci_catcher import timeutil


_BOT_TOKEN_RE = re.compile(r"bot\d{6,15}:[A-Za-z0-9_-]{20,}", re.IGNORECASE)


class SecretRedactingFilter(logging.Filter):
    """Prevents accidental Telegram bot token leakage into log files or `/log` output."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "bot" in record.msg.lower():
            record.msg = _BOT_TOKEN_RE.sub("bot<REDACTED>", record.msg)
        return True


class TzFormatter(logging.Formatter):
    """Formats record timestamps in the active display timezone (hot-switchable via /tz)."""

    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:
        return timeutil.from_timestamp(record.created).strftime(datefmt or "%Y-%m-%d %H:%M:%S")


class RingBufferHandler(logging.Handler):
    """Maintains last N formatted log lines in memory for fast Telegram `/log` inspection."""

    def __init__(self, capacity: int = 200) -> None:
        super().__init__()
        self._buffer: Deque[str] = collections.deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            msg = _BOT_TOKEN_RE.sub("bot<REDACTED>", msg)
            self._buffer.append(msg)
        except Exception:
            self.handleError(record)

    def tail(self, lines: int = 15) -> List[str]:
        items = list(self._buffer)
        return items[-max(1, lines):]


_RING_HANDLER: RingBufferHandler | None = None


def setup_logging(
    log_dir: Path,
    level: str = "INFO",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
) -> RingBufferHandler:
    """Configure stdout, rotating file, and ring buffer handlers."""
    global _RING_HANDLER
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "oci-catcher.log"

    fmt = TzFormatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redact_filter = SecretRedactingFilter()

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    stream_handler.addFilter(redact_filter)
    root.addHandler(stream_handler)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(redact_filter)
    root.addHandler(file_handler)

    ring_handler = RingBufferHandler(capacity=200)
    ring_handler.setFormatter(
        TzFormatter(fmt="%(asctime)s %(levelname)s: %(message)s", datefmt="%H:%M:%S")
    )
    ring_handler.addFilter(redact_filter)
    root.addHandler(ring_handler)

    logging.getLogger("oci").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    _RING_HANDLER = ring_handler
    return ring_handler


def get_recent_logs(lines: int = 15) -> List[str]:
    if _RING_HANDLER is None:
        return []
    return _RING_HANDLER.tail(lines)
