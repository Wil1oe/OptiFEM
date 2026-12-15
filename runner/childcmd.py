"""Child-process argv that survives FreeCAD's option parser.

FreeCAD (freecadcmd / freecad.cmd / FreeCADCmd) parses every --flag after a
script name as its own option, so a child started as
[freecadcmd, run_study.py, "--study", ...] dies with "unrecognised option".
When sys.executable is a FreeCAD binary, children are launched through
runner/optifem-run instead, which passes sys.argv via runpy.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "runner" / "optifem-run"


def is_freecad_executable(executable=None):
    name = Path(executable if executable is not None else (sys.executable or "")).name.lower()
    return name.startswith("freecad")


def python_child(script, *args, root=None):
    """Return argv that runs script with args under a real Python interpreter."""
    root = Path(root or ROOT)
    script = str(script)
    args = [str(item) for item in args]
    executable = sys.executable or ""
    if not executable:
        executable = "python3"
    if is_freecad_executable(executable):
        launcher = root / "runner" / "optifem-run"
        if launcher.is_file():
            return ["/bin/bash", str(launcher), script] + args
    return [executable, script] + args
