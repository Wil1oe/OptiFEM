#!/usr/bin/env python3
"""Run_study shim for the short soak proof: always uses the stub variant."""

import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Mod"))
sys.path.insert(0, str(ROOT))
sys.argv = ["run_study.py"] + sys.argv[1:] + ["--stub-script", str(ROOT / "tools" / "stub_variant.py")]
runpy.run_path(str(ROOT / "run_study.py"), run_name="__main__")
