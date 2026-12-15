#!/usr/bin/env python3
"""Compatibility entry point: the runner lives in Mod/OptiFEM/cli/run_study.py.

Kept so 'python3 run_study.py ...', older launchers, and tests that load this
path keep working in the repository and extracted bundle. The code is executed
into this module's globals (with __file__ pointing at the real runner) so
functions defined there keep one shared set of module globals.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "Mod" / "OptiFEM" / "cli" / "run_study.py"
if not TARGET.is_file():
    sys.stderr.write("run_study: missing %s\n" % TARGET)
    raise SystemExit(2)
if str(ROOT / "Mod") not in sys.path:
    sys.path.insert(0, str(ROOT / "Mod"))

_source = TARGET.read_text(encoding="utf-8")
_namespace = globals()
_previous = _namespace.get("__file__")
_namespace["__file__"] = str(TARGET)
try:
    exec(compile(_source, str(TARGET), "exec"), _namespace)
finally:
    _namespace["__file__"] = _previous
