"""T-249 (G-137): a memory-guard refusal in test setup is a counted SKIP.

On a low-memory machine the guard's SystemExit in TestBambooPins.setUpClass
escaped unittest's 'except Exception' and ended the golden category. Now
every setUp/setUpClass the harness runs turns the guard's refusal into
unittest.SkipTest('memory guard refused: ...'), run_tests counts those skips
separately ('skipped (memory guard): N'), and any other SystemExit in setup
is an error instead of a stopped run. Hermetic: fake setups, no solver.
"""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests import envguard  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_tests_g137", ROOT / "tests" / "run_tests.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)

PHASE_REFUSAL = ("optimize: cannot continue (memory, doe): one run needs ~9.1 GB at "
                 "8 mm (order 2), more than the 2.4 GB available after a 2.3 GB reserve")


def runner_memory_error(text):
    from OptiFEM.core import runner
    return runner.RunnerMemoryError(text)


def guard_class(exc_factory):
    class GuardedClass(unittest.TestCase):
        ran = []

        @classmethod
        def setUpClass(cls):
            raise exc_factory()

        def test_never_runs(self):
            self.ran.append("ran")
    return GuardedClass


class AfterGuard(unittest.TestCase):
    ran = []

    def test_runs_after_the_refusal(self):
        AfterGuard.ran.append("after")


class TestGuardRefusal(unittest.TestCase):
    def test_recognised_refusals(self):
        self.assertEqual(envguard.guard_refusal(SystemExit(PHASE_REFUSAL)), PHASE_REFUSAL)
        self.assertIn("memory:", envguard.guard_refusal(
            runner_memory_error("memory: one run needs 9 GB")))
        text = "x\nrun_study: cannot start: memory: one run needs ~9 GB\n"
        self.assertEqual(envguard.guard_refusal(text),
                         "run_study: cannot start: memory: one run needs ~9 GB")
        self.assertIn("cannot continue (memory)", envguard.guard_refusal(
            SystemExit("optimize: cannot continue (memory): probe peak 3 GB")))

    def test_other_exits_and_errors_are_not_refusals(self):
        for value in (SystemExit(0), SystemExit(2), SystemExit("workdir is locked"),
                      RuntimeError("cannot continue (memory, doe)"),
                      "run_study: cannot start: study has no parameters", None):
            self.assertIsNone(envguard.guard_refusal(value), value)

    def test_skip_message(self):
        skip = envguard.skip_for_guard(SystemExit(PHASE_REFUSAL))
        self.assertIsInstance(skip, unittest.SkipTest)
        self.assertEqual(str(skip), "memory guard refused: " + PHASE_REFUSAL)
        self.assertTrue(envguard.is_memory_guard_skip(str(skip)))

    def test_context_manager(self):
        with self.assertRaises(unittest.SkipTest):
            with envguard.guard_as_skip():
                raise SystemExit(PHASE_REFUSAL)
        with self.assertRaises(SystemExit):
            with envguard.guard_as_skip():
                raise SystemExit(3)
        with self.assertRaises(unittest.SkipTest):
            envguard.skip_if_guard_refused("", "run_study: cannot start: memory: x")
        envguard.skip_if_guard_refused("all fine", None)


class TestHarnessSetups(unittest.TestCase):
    def run_suite(self, *classes):
        loader = unittest.defaultTestLoader
        suite = unittest.TestSuite(loader.loadTestsFromTestCase(klass) for klass in classes)
        rt.guard_setups(suite)
        stream = io.StringIO()
        return unittest.TextTestRunner(stream=stream, verbosity=0).run(suite)

    def test_unwrapped_setupclass_exit_stops_the_run(self):
        # The defect itself: without the harness wrapper the SystemExit escapes.
        klass = guard_class(lambda: SystemExit(PHASE_REFUSAL))
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(klass)
        with self.assertRaises(SystemExit):
            unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)

    def test_setupclass_systemexit_is_a_guard_skip_and_the_run_goes_on(self):
        AfterGuard.ran = []
        klass = guard_class(lambda: SystemExit(PHASE_REFUSAL))
        result = self.run_suite(klass, AfterGuard)
        self.assertEqual(len(result.skipped), 1)
        self.assertTrue(result.skipped[0][1].startswith("memory guard refused: "))
        self.assertEqual(klass.ran, [])
        self.assertEqual(AfterGuard.ran, ["after"])
        self.assertEqual(result.errors, [])
        self.assertEqual(rt.guard_skip_count(result.skipped), 1)

    def test_runner_memory_error_in_setup_is_a_guard_skip(self):
        class SetupGuard(unittest.TestCase):
            def setUp(self):
                raise runner_memory_error("memory: one run needs 9 GB")

            def test_a(self):
                pass

            def test_b(self):
                pass
        result = self.run_suite(SetupGuard)
        self.assertEqual(len(result.skipped), 2)
        self.assertEqual(rt.guard_skip_count(result.skipped), 2)
        self.assertEqual(result.errors, [])

    def test_other_systemexit_in_setupclass_is_an_error_not_a_stop(self):
        AfterGuard.ran = []
        klass = guard_class(lambda: SystemExit("workdir is locked"))
        result = self.run_suite(klass, AfterGuard)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("SystemExit in test setup", result.errors[0][1])
        self.assertEqual(AfterGuard.ran, ["after"])
        self.assertEqual(rt.guard_skip_count(result.skipped), 0)

    def test_plain_skips_are_not_counted_as_guard_skips(self):
        class Plain(unittest.TestCase):
            @unittest.skip("no FreeCAD here")
            def test_x(self):
                pass
        result = self.run_suite(Plain)
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(rt.guard_skip_count(result.skipped), 0)

    def test_wrapping_is_idempotent(self):
        klass = guard_class(lambda: SystemExit(PHASE_REFUSAL))
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(klass)
        rt.guard_setups(suite)
        first = klass.setUpClass
        rt.guard_setups(suite)
        self.assertEqual(klass.setUpClass, first)


class TestSummaryLine(unittest.TestCase):
    def test_main_reports_guard_skips_separately(self):
        klass = guard_class(lambda: SystemExit(PHASE_REFUSAL))
        suite = unittest.TestSuite([
            unittest.defaultTestLoader.loadTestsFromTestCase(klass),
            unittest.defaultTestLoader.loadTestsFromTestCase(AfterGuard)])
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(rt, "discover", return_value=suite), \
                    mock.patch.object(rt, "ROOT", tmp):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = rt.main(["--unit"])
                report = json.loads((Path(tmp) / "test_report.json").read_text())
        self.assertEqual(code, 0)
        self.assertEqual(report["categories"]["unit"]["skipped_memory_guard"], 1)
        self.assertEqual(report["skipped_memory_guard"], 1)
        self.assertIn("unit: skipped (memory guard): 1", out.getvalue())
        self.assertIn("skipped (memory guard): 1", out.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
