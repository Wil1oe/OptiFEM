#!/usr/bin/env python3
"""S0 smoke test: import every OptiFEM core module and exit 0.

Run under freecadcmd or plain python3:

    freecadcmd tests/smoke_import.py
    python3 tests/smoke_import.py

No FreeCAD API is required by the core modules at import time.
"""

import importlib
import pkgutil
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = ROOT / "Mod"
ADDON_DIR = MOD_DIR / "OptiFEM"

for path in (str(MOD_DIR), str(ADDON_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)


def core_modules():
    names = []
    for info in pkgutil.iter_modules([str(ADDON_DIR / "core")]):
        name = info.name if hasattr(info, "name") else info[1]
        if not name.startswith("_"):
            names.append(name)
    return sorted(names)


def main():
    failures = []
    try:
        import OptiFEM  # noqa: F401
    except Exception:
        traceback.print_exc()
        return 1

    names = core_modules()
    if not names:
        print("smoke_import: FAIL: no core modules found", file=sys.stderr)
        return 1

    for name in names:
        full_name = "OptiFEM.core." + name
        try:
            importlib.import_module(full_name)
        except Exception:
            failures.append(full_name)
            print("smoke_import: FAIL: %s" % full_name, file=sys.stderr)
            traceback.print_exc()
        else:
            print("smoke_import: ok %s" % full_name)

    for required in ("hardware", "db"):
        if required not in names:
            failures.append("OptiFEM.core." + required)
            print("smoke_import: FAIL: missing core module %s" % required, file=sys.stderr)

    if failures:
        print("smoke_import: %d failure(s)" % len(failures), file=sys.stderr)
        return 1

    print("smoke_import: PASS: imported %d core modules under Python %s"
          % (len(names), sys.version.split()[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
