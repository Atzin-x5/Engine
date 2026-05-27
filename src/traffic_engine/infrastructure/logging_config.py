"""Centralised logging configuration for the infrastructure layer.

Configures a rotating file handler so every component of the application can
emit structured records to ``logs/api.log`` (under the repository root by
default). The configuration is idempotent: calling :func:`configure_logging`
multiple times will not duplicate handlers.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

LOGGER_NAME = "traffic_engine"
DEFAULT_LOG_DIR = "logs"
DEFAULT_LOG_FILE = "api.log"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MB per file
DEFAULT_BACKUP_COUNT = 5
DEFAULT_FORMAT = (
    "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
)


def _resolve_log_path(log_file: Optional[str]) -> Path:
    if log_file:
        return Path(log_file).expanduser().resolve()
    env_path = os.environ.get("TRAFFIC_ENGINE_LOG_FILE")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return Path.cwd() / DEFAULT_LOG_DIR / DEFAULT_LOG_FILE


def configure_logging(
    level: int = logging.INFO,
    log_file: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> logging.Logger:
    """Configure the ``traffic_engine`` logger with a rotating file handler.

    Returns the configured logger so callers can attach it to their modules
    via :func:`get_logger`.
    """

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    # Avoid double-logging when uvicorn already attaches its own handlers.
    logger.propagate = False

    log_path = _resolve_log_path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    if not _has_matching_file_handler(logger, log_path):
        file_handler = RotatingFileHandler(
            filename=str(log_path),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(logging.Formatter(DEFAULT_FORMAT))
        logger.addHandler(file_handler)

    if not _has_stream_handler(logger):
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(logging.Formatter(DEFAULT_FORMAT))
        logger.addHandler(stream_handler)

    logger.debug("Logging configured. Writing to %s", log_path)
    return logger


def get_logger(module_name: Optional[str] = None) -> logging.Logger:
    """Return a child logger nested under the ``traffic_engine`` namespace."""

    if module_name:
        return logging.getLogger(f"{LOGGER_NAME}.{module_name}")
    return logging.getLogger(LOGGER_NAME)


def _has_matching_file_handler(logger: logging.Logger, log_path: Path) -> bool:
    target = str(log_path)
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler) and handler.baseFilename == target:
            return True
    return False


def _has_stream_handler(logger: logging.Logger) -> bool:
    for handler in logger.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, RotatingFileHandler
        ):
            return True
    return False
