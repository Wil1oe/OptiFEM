"""Per-user configuration, log, and database paths.

No machine-specific path is compiled into the addon. Everything is derived from
environment variables or the platform's standard user directories.
"""

import os
import sys
from pathlib import Path

APP_DIR = "OptiFEM"
CONFIG_ENV = "OPTIFEM_CONFIG_DIR"
LOG_ENV = "OPTIFEM_LOG_DIR"
DB_ENV = "OPTIFEM_DB_PATH"


def _user_config_root():
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return Path(base) if base else Path.home() / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    base = os.environ.get("XDG_CONFIG_HOME")
    return Path(base) if base else Path.home() / ".config"


def config_dir():
    """Return the OptiFEM config directory (created lazily by ensure_layout)."""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return _user_config_root() / APP_DIR


def log_dir():
    override = os.environ.get(LOG_ENV)
    if override:
        return Path(override).expanduser()
    return config_dir() / "logs"


def database_path():
    override = os.environ.get(DB_ENV)
    if override:
        return Path(override).expanduser()
    return config_dir() / "optifem.db"


def ensure_layout():
    """Create the config and log directories, returning their paths."""
    result = {"config": config_dir(), "logs": log_dir()}
    for path in result.values():
        path.mkdir(parents=True, exist_ok=True)
    return result
