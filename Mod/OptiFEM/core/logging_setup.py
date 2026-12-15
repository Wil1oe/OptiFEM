"""Logging setup shared by the GUI, Init.py, and the worker.

A single `optifem` logger writes to stderr and to a rotating file in the config
directory. `setup_logging()` is idempotent; `force=True` rebuilds handlers and
is intended for tests.
"""

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from OptiFEM.core import paths

LOGGER_NAME = "optifem"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3


def get_logger(name=None):
    """Return the prefixed OptiFEM logger for `name`."""
    if not name:
        return logging.getLogger(LOGGER_NAME)
    if name.startswith(LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger("%s.%s" % (LOGGER_NAME, name))


def _coerce_level(level):
    if isinstance(level, int):
        return level
    text = str(level or os.environ.get("OPTIFEM_LOG_LEVEL", "INFO")).upper()
    return getattr(logging, text, logging.INFO)


def _clear_handlers(logger):
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def setup_logging(level=None, log_file=None, force=False):
    """Configure and return the `optifem` logger.

    Args:
        level: logging level name or number; defaults to OPTIFEM_LOG_LEVEL/INFO.
        log_file: explicit log file; defaults to <config>/logs/optifem.log.
        force: replace existing handlers even if already configured.
    """
    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_optifem_configured", False) and not force:
        return logger

    _clear_handlers(logger)
    logger.setLevel(_coerce_level(level))
    logger.propagate = False
    formatter = logging.Formatter(LOG_FORMAT)

    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    logger.addHandler(stream)

    try:
        target = Path(log_file).expanduser() if log_file else paths.log_dir() / "optifem.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            str(target), maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        logger._optifem_log_path = str(target)
    except OSError as exc:
        logger.warning("OptiFEM: file logging disabled (%s)", exc)
        logger._optifem_log_path = ""

    logger._optifem_configured = True
    return logger


def shutdown_logging():
    """Close handlers and allow a later setup_logging() to reconfigure."""
    logger = logging.getLogger(LOGGER_NAME)
    _clear_handlers(logger)
    logger._optifem_configured = False


def log_path():
    """Return the configured log path, or an empty string when file logging is off."""
    return getattr(logging.getLogger(LOGGER_NAME), "_optifem_log_path", "")
