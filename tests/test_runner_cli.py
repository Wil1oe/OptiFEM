"""S7: canonical launcher tests (S5-DEV-001)."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "runner" / "optifem-run"


class TestLauncher(unittest.TestCase):
    def test_launcher_exists_and_is_executable(self):
        self.assertTrue(LAUNCHER.is_file())
        if os.name != "nt":
            self.assertTrue(os.access(LAUNCHER, os.X_OK), "launcher is not executable")

    def test_usage_error_without_script(self):
        result = subprocess.run(["bash", str(LAUNCHER)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)

    def test_missing_script_is_rejected(self):
        result = subprocess.run(["bash", str(LAUNCHER), "does-not-exist.py"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("no such script", result.stderr)

    def test_scripts_run_under_runpy_with_sys_argv(self):
        if shutil.which("freecadcmd") is None and shutil.which("freecad.cmd") is None:
            self.skipTest("no FreeCAD console binary")
        probe = ROOT / "tests" / "_runner_probe.py"
        probe.write_text(
            "import json, sys\n"
            "print(json.dumps({'argv': sys.argv, 'main': __name__}))\n")
        try:
            result = subprocess.run(
                ["bash", str(LAUNCHER), str(probe), "--flag", "value with space"],
                capture_output=True, text=True, timeout=120)
        finally:
            probe.unlink()
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        payload = json.loads([line for line in result.stdout.splitlines()
                              if line.startswith("{")][-1])
        self.assertEqual(payload["argv"][1:], ["--flag", "value with space"])
        self.assertEqual(payload["main"], "__main__")


if __name__ == "__main__":
    unittest.main(verbosity=2)
