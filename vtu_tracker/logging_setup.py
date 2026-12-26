"""Logging configuration with secret/credential redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/]+=*", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(bot)[0-9]{6,}:[A-Za-z0-9_-]{20,}"), r"\1[REDACTED]"),
    (
        re.compile(r"((?:cookie|set-cookie|authorization|x-xsrf-token|x-csrf-token)\s*[:=]\s*)([^\s,;]+)", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"([?&](?:token|access_token|api_key|key)=)([^&\s]+)", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)


def redact_sensitive(text: str) -> str:
    """Mask bearer tokens, cookies, auth headers, and Telegram bot tokens."""
    masked = text
    for pattern, replacement in _SECRET_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


class RedactingFilter(logging.Filter):
    """Logging filter that redacts sensitive credentials from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_sensitive(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: redact_sensitive(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def setup_logging(
    log_level: str = "INFO",
    log_file_path: Optional[Path] = None,
) -> logging.Logger:
    """Configure root logger for vtu_tracker with console and rotating file output."""
    logger = logging.getLogger("vtu_tracker")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.propagate = False

    # Avoid duplicate handlers if called multiple times
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = RedactingFilter()

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.addFilter(redactor)
    logger.addHandler(console_handler)

    if log_file_path is not None:
        log_file_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=log_file_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        logger.addHandler(file_handler)

    return logger
