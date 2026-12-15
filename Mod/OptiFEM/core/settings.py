"""OptiFEM settings that belong to the machine, not to one study (T-240).

Only the Offload-over-SSH choices live here: the Run tab's 'Offload to'
target, the SSH host (an ssh-config alias or user@host) and the remote
folder, plus (T-252, F-12) 'notify_runs', the Run tab's 'Notify when runs
finish' switch (a boolean, default on). Passwords are never stored: only the
whitelisted keys below are written, and the SSH login always uses the
operator's own keys.

File: <OptiFEM app data>/OptiFEM/config/settings.json (OPTIFEM_SETTINGS_FILE
overrides it; tests point OPTIFEM_APPDATA at a temp folder).
"""

import json
import os
from pathlib import Path

KEYS = ("offload_target", "offload_host", "offload_remote_dir", "notify_runs")
TARGETS = ("local", "ssh")
BOOLEAN_KEYS = ("notify_runs",)
DEFAULTS = {"offload_target": "local", "offload_host": "", "offload_remote_dir": "",
            "notify_runs": True}


def _boolean(value, default=True):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def settings_path(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("OPTIFEM_SETTINGS_FILE"):
        return Path(os.path.expanduser(environ["OPTIFEM_SETTINGS_FILE"]))
    from OptiFEM.core import paraview
    return paraview.appdata_dir() / "OptiFEM" / "config" / "settings.json"


def _clean(values):
    clean = {}
    for key in KEYS:
        if key not in (values or {}):
            continue
        value = values[key]
        if key in BOOLEAN_KEYS:
            clean[key] = _boolean(value, DEFAULTS[key])
            continue
        value = "" if value is None else str(value).strip()
        if key == "offload_target" and value not in TARGETS:
            value = "local"
        clean[key] = value[:512]
    return clean


def load(path=None):
    """The saved values merged over the defaults (unknown keys dropped)."""
    values = dict(DEFAULTS)
    try:
        data = json.loads(Path(path or settings_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        values.update(_clean(data))
    return values


def save(values, path=None):
    """Merge the whitelisted keys of values into the file; returns the saved
    dict (only KEYS, never anything else such as a password)."""
    path = Path(path or settings_path())
    current = load(path)
    current.update(_clean(values))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    temp.write_text(json.dumps({key: current[key] for key in KEYS}, indent=2,
                               sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(temp), str(path))
    return {key: current[key] for key in KEYS}


__all__ = ["KEYS", "TARGETS", "BOOLEAN_KEYS", "DEFAULTS", "settings_path", "load", "save"]
