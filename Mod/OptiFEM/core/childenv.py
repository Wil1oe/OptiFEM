"""Environment for the child processes OptiFEM starts (G-130).

A FreeCAD (AppImage) launcher exports PYTHONHOME (and PREFIX,
PATH_TO_FREECAD_LIBDIR) so FreeCAD's own Python starts; every system python3
that FreeCAD then starts inherits them and dies with "No module named
'encodings'". So a child that is NOT FreeCAD gets an environment without
them:

- PYTHONHOME is always dropped (it names FreeCAD's interpreter, never the
  child's);
- PYTHONPATH is dropped too, except inside the FreeCAD snap, where the snap
  sets it for its own python3 (same 3.12 interpreter; matplotlib and numpy
  come from it - T-249 probe, evidence/T-249/scripts/envprobe.py);
- the FreeCAD-only names the launcher lists in OPTIFEM_FREECAD_ENV
  (tools/offload/freecadcmd) are dropped, and PREFIX/PATH_TO_FREECAD_LIBDIR
  are dropped when they point into the FreeCAD tree PYTHONHOME names.

A child that IS FreeCAD (freecadcmd, freecad.cmd, FreeCADCmd, or an
optifem-run launcher that starts it) keeps the caller's values unchanged.
"""

import os
from pathlib import Path

FREECAD_ENV_MARKER = "OPTIFEM_FREECAD_ENV"
FREECAD_LIB_ENV = ("PREFIX", "PATH_TO_FREECAD_LIBDIR")
LAUNCHERS = ("optifem-run",)


def in_snap(environ=None):
    environ = os.environ if environ is None else environ
    return bool(environ.get("SNAP") or environ.get("SNAP_NAME"))


def is_freecad_command(argv):
    """True when argv starts FreeCAD (directly or through optifem-run)."""
    argv = [str(item) for item in (argv or [])]
    if not argv:
        return False
    first = Path(argv[0]).name.lower()
    if first.startswith("freecad"):
        return True
    if first in LAUNCHERS:
        return True
    if first in ("bash", "sh") and len(argv) > 1:
        return Path(argv[1]).name in LAUNCHERS
    return False


def _inside(path, root):
    if not path or not root:
        return False
    path = os.path.abspath(str(path))
    root = os.path.abspath(str(root))
    return path == root or path.startswith(root.rstrip("/") + "/")


def python_env(environ=None, **extra):
    """A copy of environ for a system python3 child (see module doc); extra
    values (for example PYTHONPATH=<addon>/Mod) are set afterwards."""
    env = dict(os.environ if environ is None else environ)
    home = env.pop("PYTHONHOME", None)
    marker = env.get(FREECAD_ENV_MARKER, "")
    for name in marker.replace(",", " ").split():
        if name != "PYTHONPATH" or not in_snap(env):
            env.pop(name, None)
    for name in FREECAD_LIB_ENV:
        value = env.get(name)
        if value and home and (_inside(value, home) or
                               _inside(home, value)):
            env.pop(name, None)
    if not in_snap(env):
        env.pop("PYTHONPATH", None)
    for key, value in extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def freecad_env(environ=None, **extra):
    """A copy of environ for a FreeCAD child: the caller's values stay."""
    env = dict(os.environ if environ is None else environ)
    for key, value in extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


def env_for(argv, environ=None, **extra):
    """freecad_env for a FreeCAD command, python_env for anything else."""
    if is_freecad_command(argv):
        return freecad_env(environ, **extra)
    return python_env(environ, **extra)
