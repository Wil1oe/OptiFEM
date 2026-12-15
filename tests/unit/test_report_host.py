"""T-178: host report rendering must not require FreeCAD."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "run_study.py"
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
PYTHON = shutil.which("python3") or sys.executable


def _exe(path):
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


class TestHostReport(unittest.TestCase):
    def test_report_does_not_import_freecad(self):
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "export"
            export.mkdir()
            result = subprocess.run(
                [PYTHON, str(CLI), "--report", "--export-dir", str(export),
                 "--report-dir", str(Path(tmp) / "report"),
                 "--report-backend", "html"],
                capture_output=True, text=True, timeout=120,
                env=dict(os.environ))
        self.assertNotEqual(result.returncode, 3, result.stderr[-800:])
        self.assertNotIn("FreeCAD is not importable", result.stderr)
        self.assertIn("no export_manifest.json", result.stderr)

    def test_host_pdflatex_comes_from_path(self):
        from OptiFEM.core import report
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            pdflatex = _exe(bindir / "pdflatex")
            env = {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                   "OPTIFEM_APPDATA": str(Path(tmp) / "appdata")}
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(report.resolve_pdflatex(), str(pdflatex))


if __name__ == "__main__":
    unittest.main(verbosity=2)
