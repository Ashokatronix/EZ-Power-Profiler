"""Structured rotating file and console logging setup."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config.settings import LOGS_DIR, ensure_data_dirs

_LOG_FILE_NAME = "coin_cell_simulator.log"
_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"


def get_log_file_path() -> Path:
    """Return the path of the active rotating application log file."""
    return LOGS_DIR / _LOG_FILE_NAME


def setup_logging(level: str = "INFO", log_dir: Path | None = None) -> Path:
    """Configure root logger with rotating file handler and console output."""
    target_dir = log_dir or LOGS_DIR
    if log_dir is None:
        ensure_data_dirs()
    else:
        target_dir.mkdir(parents=True, exist_ok=True)

    log_path = target_dir / _LOG_FILE_NAME
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    root = logging.getLogger()
    root.setLevel(numeric_level)

    # Avoid duplicating handlers if called multiple times (e.g., tests)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(_LOG_FORMAT)

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)

    root.addHandler(file_handler)
    root.addHandler(console_handler)
    logging.getLogger(__name__).info("Logging initialized (level=%s, file=%s)", level.upper(), log_path)
    return log_path
