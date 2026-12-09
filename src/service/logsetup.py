"""The error log file: every WARNING and ERROR of the service in one place. Env used here: none (the folder is `LOG_DIR`, set in settings.py).

Line format:  [2026-12-09 14:03:11] ERROR service: message   (date with year, time, level, logger, text).
The text is already PII-masked: `install_log_masking()` masks every record when it is created, before any handler sees it.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

ERROR_LOG_NAME = "errors.log"
LINE_FORMAT = "[%(asctime)s] %(levelname)s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_BYTES, BACKUPS = 5_000_000, 3
# uvicorn's own logger has propagate=False, so the root handler alone would miss its errors.
LOGGERS = ("", "uvicorn")


def install_error_log(log_dir: str | Path) -> logging.Handler:
    """Attach the WARNING+ file handler (idempotent per folder); returns it so `lifespan` can remove it on shutdown."""
    folder = Path(log_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = str((folder / ERROR_LOG_NAME).resolve())
    handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter(LINE_FORMAT, DATE_FORMAT))
    handler.set_name(f"service-error-log:{path}")
    for name in LOGGERS:
        logger = logging.getLogger(name)
        for old in [h for h in logger.handlers if h.get_name() == handler.get_name()]:
            logger.removeHandler(old)
            old.close()
        logger.addHandler(handler)
    return handler


def remove_error_log(handler: logging.Handler | None) -> None:
    if handler is None:
        return
    for name in LOGGERS:
        logging.getLogger(name).removeHandler(handler)
    handler.close()
