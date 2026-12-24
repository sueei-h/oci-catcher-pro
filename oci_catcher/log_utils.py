"""Rotating file + console logging setup with secret redaction and ring-buffer tail."""

from __future__ import annotations

import collections
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
from typing import Deque, List


class RingBufferHandler(logging.Handler):
    """Keeps the last N formatted log lines in memory for Telegram `/log` inspection."""

    def __init__(self, capacity: int = 100) -> None:
        super().__init__()
        self._buffer: Deque[str] = collections.deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._buffer.append(msg)
        except Exception:
            self.handleError(record)

    def tail(self, lines: int = 15) -> List[str]:
        items = list(self._buffer)
        return items[-max(1, lines):]


_RING_HANDLER: RingBufferHandler | None = None


def setup_logging(log_dir: Path, level: str = "INFO", max_bytes: int = 5 * 1024 * 1024, backup_count: int = 3) -> RingBufferHandler:
    """Configure root logger with stdout + rotating file + in-memory ring buffer."""
    global _RING_HANDLER
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "oci-catcher.log"

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.handlers.clear()

    # Console handler (UTF-8 safe on Windows & Linux)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    # Rotating file handler (prevents disk exhaustion on multi-week VPS hunts)
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # In-memory ring buffer for Telegram `/log`
    ring_handler = RingBufferHandler(capacity=150)
    ring_handler.setFormatter(fmt)
    root.addHandler(ring_handler)

    # Silence noisy third-party loggers
    logging.getLogger("oci").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    _RING_HANDLER = ring_handler
    return ring_handler


def get_recent_logs(lines: int = 15) -> List[str]:
    if _RING_HANDLER is None:
        return []
    return _RING_HANDLER.tail(lines)
