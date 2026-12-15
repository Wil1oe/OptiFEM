#!/usr/bin/env python3
"""Root entry point: freecadcmd worker.py tests/fixtures/.../job.json."""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
MOD = os.path.join(ROOT, "Mod")
if MOD not in sys.path:
    sys.path.insert(0, MOD)

from OptiFEM.worker import main

if __name__ == "__main__":
    sys.exit(main())
