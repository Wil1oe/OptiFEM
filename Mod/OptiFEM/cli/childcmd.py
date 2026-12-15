"""Child-process argv that survives FreeCAD's option parser.

Addon copy of runner/childcmd.py: the launcher ships with the workbench, so a
campaign started from the installed addon (no extracted bundle) still finds it.
"""

import sys
from pathlib import Path

ADDON = Path(__file__).resolve().parents[1]
LAUNCHER = ADDON / "cli" / "optifem-run"


def is_freecad_executable(executable=None):
    name = Path(executable if executable is not None else (sys.executable or "")).name.lower()
    return name.startswith("freecad")


def python_child(script, *args, root=None):
    """Return argv that runs script with args under a real Python interpreter."""
    script = str(script)
    args = [str(item) for item in args]
    executable = sys.executable or ""
    if not executable:
        executable = "python3"
    if is_freecad_executable(executable):
        launcher = LAUNCHER
        if root is not None:
            candidate = Path(root) / "cli" / "optifem-run"
            if candidate.is_file():
                launcher = candidate
        if launcher.is_file():
            return ["/bin/bash", str(launcher), script] + args
    return [executable, script] + args
