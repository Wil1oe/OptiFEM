"""T-252 (G-142): run_tests exits with the real category result before a
Qt/FreeCAD teardown crash.

freecadcmd crashed (offscreen SIGSEGV) in teardown after every category
passed, so snap and container '--all' ended with exit 1. The fixture here is
a copy of tests/run_tests.py in a temp tree with one tiny category, run in a
subprocess by a wrapper that registers a teardown crash (atexit SIGSEGV) and
can pose as FreeCAD (a 'FreeCAD' module in sys.modules). Under 'FreeCAD' the
harness must exit 0 / 1 with the report written; as plain python the crash
still shows (the control).
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import run_tests  # noqa: E402

WRAPPER = textwrap.dedent('''
    import atexit, importlib.machinery, os, runpy, signal, sys, types
    script = sys.argv[1]
    if os.environ.get("FAKE_FREECAD") == "1":
        module = types.ModuleType("FreeCAD")
        module.__spec__ = importlib.machinery.ModuleSpec("FreeCAD", None)
        sys.modules["FreeCAD"] = module

    def teardown_crash():
        sys.stdout.flush()
        os.kill(os.getpid(), signal.SIGSEGV)
    atexit.register(teardown_crash)
    sys.argv = [script] + sys.argv[2:]
    runpy.run_path(script, run_name="__main__")
''')

PASSING = textwrap.dedent('''
    import unittest

    class TestOk(unittest.TestCase):
        def test_ok(self):
            self.assertTrue(True)
''')

FAILING = PASSING.replace("self.assertTrue(True)", "self.assertTrue(False)")


def python3():
    """A plain Python interpreter (under freecadcmd sys.executable may be
    the FreeCAD binary)."""
    if os.path.basename(sys.executable or "").lower().startswith("python"):
        return sys.executable
    return shutil.which("python3") or "python3"


class TestHardExitDecision(unittest.TestCase):
    def test_under_freecad_only(self):
        self.assertTrue(run_tests.hard_exit_wanted({}, {"FreeCAD": object()}))
        self.assertTrue(run_tests.hard_exit_wanted({}, {"FreeCADGui": object()}))
        plain = run_tests.hard_exit_wanted({}, {})
        self.assertEqual(plain, os.path.basename(sys.executable).lower()
                         .startswith("freecad"))
        self.assertFalse(run_tests.hard_exit_wanted(
            {run_tests.HARD_EXIT_ENV: "0"}, {"FreeCAD": object()}))
        self.assertTrue(run_tests.hard_exit_wanted({run_tests.HARD_EXIT_ENV: "1"}, {}))

    def test_finish_uses_os_exit_under_freecad(self):
        calls = []
        code = run_tests.finish(1, {}, {"FreeCAD": object()}, exit_now=calls.append)
        self.assertEqual((code, calls), (1, [1]))
        with self.assertRaises(SystemExit) as caught:
            run_tests.finish(0, {run_tests.HARD_EXIT_ENV: "0"}, {}, exit_now=calls.append)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(calls, [1])


class TestExitCodeWithTeardownCrash(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t252-g142-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.tree = self.tmp / "tree"
        (self.tree / "tests" / "unit").mkdir(parents=True)
        shutil.copy2(str(ROOT / "tests" / "run_tests.py"),
                     str(self.tree / "tests" / "run_tests.py"))
        (self.tree / "tests" / "__init__.py").write_text("")
        (self.tree / "tests" / "unit" / "__init__.py").write_text("")
        self.wrapper = self.tmp / "wrapper" / "crash_at_teardown.py"
        self.wrapper.parent.mkdir()
        self.wrapper.write_text(WRAPPER)

    def run_fixture(self, test_source, fake_freecad):
        (self.tree / "tests" / "unit" / "test_tiny.py").write_text(test_source)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("OPTIFEM_")
               and key not in ("PYTHONPATH", "PYTHONHOME")}
        env.update(FAKE_FREECAD="1" if fake_freecad else "0", HOME=str(self.tmp))
        proc = subprocess.run(
            [python3(), "-I", str(self.wrapper),
             str(self.tree / "tests" / "run_tests.py"), "--unit", "--json"],
            cwd=str(self.tmp), env=env, capture_output=True, text=True, timeout=300)
        report_path = self.tree / "test_report.json"
        report = json.loads(report_path.read_text()) if report_path.is_file() else None
        return proc, report

    def test_all_pass_exits_zero_despite_the_crash(self):
        proc, report = self.run_fixture(PASSING, fake_freecad=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertEqual(report["categories"]["unit"]["status"], "pass")
        printed = json.loads(proc.stdout[proc.stdout.index("{"):])
        self.assertEqual(printed, report, "--json prints the same report")

    def test_a_failure_exits_one_despite_the_crash(self):
        proc, report = self.run_fixture(FAILING, fake_freecad=True)
        self.assertEqual(proc.returncode, 1, proc.stderr[-2000:])
        self.assertEqual(report["categories"]["unit"]["status"], "fail")

    def test_control_plain_python_still_shows_the_crash(self):
        proc, report = self.run_fixture(PASSING, fake_freecad=False)
        self.assertEqual(proc.returncode, -signal.SIGSEGV,
                         "the fixture really crashes at teardown")
        self.assertEqual(report["categories"]["unit"]["status"], "pass",
                         "the report was written before the crash")

    def test_report_shape_is_unchanged(self):
        _proc, report = self.run_fixture(PASSING, fake_freecad=True)
        self.assertEqual(sorted(report), sorted(
            ["timestamp", "python", "categories", "prerequisites", "manual_required",
             "isolation", "skipped_memory_guard"]))
        self.assertEqual(sorted(report["categories"]["unit"]), sorted(
            ["status", "discovered", "tests", "failures", "errors", "skipped",
             "skipped_memory_guard", "duration_s"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
