"""G-047: empty --study/--workdir must be parser errors."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "runner" / "optifem-run"


def freecad_cli():
    for name in ("freecad.cmd", "freecadcmd", "FreeCADCmd"):
        found = shutil.which(name)
        if found:
            return found
    return None


def run(*args):
    # Inside FreeCAD, sys.executable is the FreeCAD launcher and would parse
    # --study itself; the canonical wrapper forwards argv through runpy.
    return subprocess.run([str(LAUNCHER), "run_study.py", *args],
                          capture_output=True, text=True, timeout=120)


@unittest.skipUnless(freecad_cli(), "FreeCAD console launcher not available")
class TestEmptyPaths(unittest.TestCase):
    def test_empty_study_is_a_parser_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run("--study", "", "--workdir", tmp)
        self.assertEqual(result.returncode, 2, result.stderr[-500:])
        self.assertIn("--study must not be empty", result.stderr)

    def test_blank_workdir_is_a_parser_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            study = Path(tmp) / "study.json"
            study.write_text("{}")
            result = run("--study", str(study), "--workdir", "  ")
        self.assertEqual(result.returncode, 2, result.stderr[-500:])
        self.assertIn("--workdir must not be empty", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
