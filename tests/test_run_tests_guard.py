"""S7b: run_tests.py empty-category guard and per-test timeout tests."""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("run_tests_guard", ROOT / "tests" / "run_tests.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)


class Sample(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)


class TestCategoryStatus(unittest.TestCase):
    def test_zero_tests_is_empty_not_pass(self):
        self.assertEqual(rt.category_status(0, 0, 0), "empty")


    def test_failures_make_fail(self):
        self.assertEqual(rt.category_status(3, 1, 0), "fail")
        self.assertEqual(rt.category_status(3, 0, 1), "fail")


    def test_clean_run_is_pass(self):
        self.assertEqual(rt.category_status(3, 0, 0), "pass")


class TestEmptyCategoryMain(unittest.TestCase):
    def run_main(self, suite):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(rt, "discover", return_value=suite), \
                 mock.patch.object(rt, "ROOT", tmp):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    code = rt.main(["--unit"])
                report = json.loads((Path(tmp) / "test_report.json").read_text())
        return code, report, buffer.getvalue()

    def test_empty_category_exits_nonzero(self):
        code, report, output = self.run_main(unittest.TestSuite())
        self.assertEqual(code, 1)
        self.assertEqual(report["categories"]["unit"]["status"], "empty")
        self.assertEqual(report["categories"]["unit"]["discovered"], 0)
        self.assertIn("NO TESTS DISCOVERED", output)

    def test_populated_category_exits_zero(self):
        suite = unittest.TestSuite([Sample("test_ok")])
        code, report, _output = self.run_main(suite)
        self.assertEqual(code, 0)
        self.assertEqual(report["categories"]["unit"]["status"], "pass")
        self.assertEqual(report["categories"]["unit"]["discovered"], 1)


class TestPerTestTimeout(unittest.TestCase):
    def test_timer_armed_and_cleared(self):
        result = rt._PerTestTimeoutResult(io.StringIO(), True, 0)
        result.timeout = 5
        case = Sample("test_ok")
        with mock.patch.object(rt.signal, "setitimer") as setitimer:
            result.startTest(case)
            setitimer.assert_called_once()
            self.assertEqual(setitimer.call_args[0][0], rt.signal.ITIMER_REAL)
            self.assertEqual(setitimer.call_args[0][1], 5)
            result.stopTest(case)
            self.assertEqual(setitimer.call_args[0][1], 0)

    def test_timeout_zero_disarms(self):
        result = rt._PerTestTimeoutResult(io.StringIO(), True, 0)
        with mock.patch.object(rt.signal, "setitimer") as setitimer:
            result.startTest(Sample("test_ok"))
            setitimer.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
