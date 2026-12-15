"""OptiFEM startup hook.

FreeCAD executes this file for both console and GUI sessions. It prepares the
per-user config directory, logging, and the SQLite schema. Startup problems are
reported but never abort FreeCAD.
"""

import os
import sys

def _locate_addon_dir():
    """Return the addon directory without assuming __file__ exists.

    FreeCAD 1.1's addon loader executes Init.py without defining __file__.
    Prefer the real file location, then the FreeCAD user Mod path, then a
    package already on sys.path.
    """
    try:
        file_path = __file__
    except NameError:
        file_path = None
    if file_path:
        return os.path.dirname(os.path.abspath(file_path))

    try:
        import FreeCAD

        user_data = FreeCAD.getUserAppDataDir()
    except Exception:
        user_data = None
    if user_data:
        candidate = os.path.join(user_data, "Mod", "OptiFEM")
        if os.path.isdir(candidate):
            return candidate

    for entry in sys.path:
        if not entry:
            continue
        candidate = os.path.join(entry, "OptiFEM")
        if os.path.isdir(candidate):
            return candidate
    return None


_ADDON_DIR = _locate_addon_dir()
if _ADDON_DIR:
    _MOD_DIR = os.path.dirname(_ADDON_DIR)
    for _path in (_MOD_DIR, _ADDON_DIR):
        if _path not in sys.path:
            sys.path.insert(0, _path)


def _startup():
    from OptiFEM import __version__
    from OptiFEM.core import db, logging_setup, paths

    paths.ensure_layout()
    log = logging_setup.setup_logging()
    try:
        db.init_db()
    except Exception:  # pragma: no cover - defensive startup path
        log.exception("OptiFEM: could not initialise the SQLite database")
    log.info("OptiFEM %s initialised; config=%s", __version__, paths.config_dir())
    return log


try:
    _startup()
except Exception as _exc:  # pragma: no cover - defensive startup path
    try:
        import FreeCAD

        FreeCAD.Console.PrintWarning("OptiFEM startup warning: %s\n" % _exc)
    except Exception:
        pass
