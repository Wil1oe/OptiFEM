"""T-224 (G-104): solving tests see the real /proc/meminfo.

The fake meminfo is scoped to the unit test that asks for it; production
honours OPTIFEM_MEMINFO only with OPTIFEM_TESTING=1; run_tests.py starts a
solving category only when no override is set.
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_advisor as advisor  # noqa: E402
from tests.envguard import FakeMeminfoMixin, fake_meminfo  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_tests_t224", ROOT / "tests" / "run_tests.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)

GIB = 1024 ** 3
KEYS = ("OPTIFEM_MEMINFO", "OPTIFEM_TESTING")


@contextlib.contextmanager
def saved_env(**values):
    """Set/unset KEYS for one test and restore them after."""
    saved = {key: os.environ.get(key) for key in KEYS}
    try:
        for key in KEYS:
            os.environ.pop(key, None)
        for key, value in values.items():
            os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def huge_meminfo(directory):
    """A meminfo no real machine has: 4096 GB available."""
    path = Path(directory) / "meminfo"
    path.write_text("MemTotal: %d kB\nMemAvailable: %d kB\n"
                    % (8192 * GIB // 1024, 4096 * GIB // 1024))
    return str(path)


class TestFakeScope(unittest.TestCase):
    def test_applied_inside_and_unset_after(self):
        with saved_env():
            with fake_meminfo(available_gb=3, total_gb=8) as fake:
                self.assertEqual(os.environ["OPTIFEM_MEMINFO"], fake.path)
                self.assertEqual(os.environ["OPTIFEM_TESTING"], "1")
                info = advisor.meminfo()
                self.assertEqual(info["available"], 3 * GIB)
                self.assertEqual(info["total"], 8 * GIB)
                path = fake.path
            self.assertNotIn("OPTIFEM_MEMINFO", os.environ)
            self.assertNotIn("OPTIFEM_TESTING", os.environ)
            self.assertFalse(os.path.exists(path))

    def test_previous_values_restored_even_on_error(self):
        with saved_env(OPTIFEM_MEMINFO="/proc/meminfo", OPTIFEM_TESTING="0"):
            with self.assertRaises(RuntimeError):
                with fake_meminfo(available_gb=1):
                    raise RuntimeError("boom")
            self.assertEqual(os.environ["OPTIFEM_MEMINFO"], "/proc/meminfo")
            self.assertEqual(os.environ["OPTIFEM_TESTING"], "0")

    def test_mixin_scopes_to_one_test(self):
        seen = {}

        class Probe(FakeMeminfoMixin, unittest.TestCase):
            FAKE_MEMINFO_GB = (5.0, 10.0)

            def test_probe(self):
                seen["info"] = advisor.meminfo()
                seen["path"] = os.environ.get("OPTIFEM_MEMINFO")

        with saved_env():
            result = unittest.TestResult()
            Probe("test_probe").run(result)
            self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
            self.assertEqual(seen["info"]["available"], 5 * GIB)
            self.assertTrue(seen["path"])
            self.assertNotIn("OPTIFEM_MEMINFO", os.environ)
            self.assertNotIn("OPTIFEM_TESTING", os.environ)


class TestProductionOverrideGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="t224-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        advisor._OVERRIDE_WARNED.clear()

    def test_override_ignored_without_testing_flag(self):
        fake = huge_meminfo(self.tmp)
        err = io.StringIO()
        with saved_env(OPTIFEM_MEMINFO=fake), contextlib.redirect_stderr(err):
            self.assertIsNone(advisor.meminfo_override())
            info = advisor.meminfo()
        self.assertIn("ignored", err.getvalue())
        self.assertIn("OPTIFEM_TESTING=1", err.getvalue())
        self.assertIn("/proc/meminfo", err.getvalue())
        real = advisor.meminfo("/proc/meminfo")
        if real is None:  # no /proc here: the fake must still not be read
            self.assertIsNone(info)
        else:
            self.assertLess(info["available"], 4096 * GIB)
            self.assertEqual(info["total"], real["total"])

    def test_flag_other_than_one_does_not_enable(self):
        fake = huge_meminfo(self.tmp)
        with saved_env(OPTIFEM_MEMINFO=fake, OPTIFEM_TESTING="true"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(advisor.meminfo_override())

    def test_warning_once_per_path(self):
        fake = huge_meminfo(self.tmp)
        err = io.StringIO()
        with saved_env(OPTIFEM_MEMINFO=fake), contextlib.redirect_stderr(err):
            advisor.meminfo()
            advisor.meminfo()
        self.assertEqual(err.getvalue().count("ignored"), 1)

    def test_override_honoured_with_testing_flag(self):
        fake = huge_meminfo(self.tmp)
        with saved_env(OPTIFEM_MEMINFO=fake, OPTIFEM_TESTING="1"):
            self.assertEqual(advisor.meminfo_override(), fake)
            self.assertEqual(advisor.meminfo()["available"], 4096 * GIB)

    def test_proc_meminfo_is_not_an_override(self):
        err = io.StringIO()
        with saved_env(OPTIFEM_MEMINFO="/proc/meminfo"), contextlib.redirect_stderr(err):
            self.assertIsNone(advisor.meminfo_override())
        self.assertEqual(err.getvalue(), "")

    def test_explicit_path_still_wins(self):
        fake = huge_meminfo(self.tmp)
        with saved_env():
            self.assertEqual(advisor.meminfo(fake)["available"], 4096 * GIB)


class TestRunTestsScoping(unittest.TestCase):
    def test_isolation_sets_no_meminfo_and_drops_a_leaked_one(self):
        environ = {"OPTIFEM_MEMINFO": "/somewhere/fake", "OPTIFEM_TESTING": "1"}
        base = tempfile.mkdtemp(prefix="t224-iso-")
        self.addCleanup(shutil.rmtree, base, True)
        rt.isolate_environment(environ, base=base)
        self.assertNotIn("OPTIFEM_MEMINFO", environ)
        self.assertNotIn("OPTIFEM_TESTING", environ)
        self.assertIn("OPTIFEM_APPDATA", environ)

    def test_solving_categories_need_the_real_meminfo(self):
        self.assertEqual(set(rt.SOLVING_CATEGORIES), {"integration", "golden", "acceptance"})
        for category in rt.SOLVING_CATEGORIES:
            self.assertIsNone(rt.meminfo_violation(category, {}))
            self.assertIsNone(rt.meminfo_violation(
                category, {"OPTIFEM_MEMINFO": "/proc/meminfo"}))
            reason = rt.meminfo_violation(category, {"OPTIFEM_MEMINFO": "/x/meminfo"})
            self.assertIn("/x/meminfo", reason)
            self.assertIn(category, reason)
        self.assertIsNone(rt.meminfo_violation("unit", {"OPTIFEM_MEMINFO": "/x/meminfo"}))

    def run_main(self, argv, environ):
        discovered = []

        def discover(category):
            discovered.append(category)
            return unittest.TestSuite()

        with tempfile.TemporaryDirectory() as tmp, saved_env(**environ), \
                mock.patch.object(rt, "discover", side_effect=discover), \
                mock.patch.object(rt, "ROOT", tmp), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = rt.main(argv)
            report = json.loads((Path(tmp) / "test_report.json").read_text())
        return code, report, discovered

    def test_runner_fails_fast_when_a_solving_category_sees_an_override(self):
        code, report, discovered = self.run_main(
            ["--integration", "--golden"], {"OPTIFEM_MEMINFO": "/x/meminfo",
                                            "OPTIFEM_TESTING": "1"})
        self.assertEqual(code, 1)
        self.assertEqual(discovered, [])
        entry = report["categories"]["integration"]
        self.assertEqual(entry["status"], "fail")
        self.assertIn("OPTIFEM_MEMINFO", entry["reason"])
        self.assertNotIn("golden", report["categories"])

    def test_runner_starts_solving_categories_without_an_override(self):
        _code, report, discovered = self.run_main(["--integration"], {})
        self.assertEqual(discovered, ["integration"])
        self.assertEqual(report["categories"]["integration"]["status"], "empty")


if __name__ == "__main__":
    unittest.main()
