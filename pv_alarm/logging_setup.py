"""Logging configuration: rotating file handler + stdout handler.

The stdout handler ensures journald (systemd) and cron mail/redirects capture
output; the rotating file handler keeps a local audit trail under ``logs/``.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_MAX_BYTES = 5 * 1024 * 1024  # ~5 MB
_BACKUP_COUNT = 5


def setup_logging(
    base_dir: str | Path,
    level: int = logging.INFO,
    *,
    log_name: str = "monitor.log",
) -> logging.Logger:
    """Configure the root logger. Idempotent (clears existing handlers).

    Creates ``<base_dir>/logs/`` at runtime and writes ``<log_name>`` there with
    rotation, and also streams to stdout.
    """
    logs_dir = Path(base_dir) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / log_name

    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    root = logging.getLogger()
    root.setLevel(level)
    # Remove any pre-existing handlers so repeated setup calls don't duplicate.
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # pragma: no cover - defensive
            pass

    file_handler = RotatingFileHandler(
        log_path, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    stream_handler = logging.StreamHandler(stream=sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    return root
