"""T-214 (G-056): OPTIFEM_APPDATA isolates the suite; production is unchanged."""

import importlib.util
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

from OptiFEM.core import apply_optimum, paraview, pv_vendor  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_tests_isolation",
                                               ROOT / "tests" / "run_tests.py")
run_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_tests)

OVERRIDES = ("OPTIFEM_APPDATA", "APPDATA", "SNAP_USER_COMMON")


def clean_env(**extra):
    env = {key: value for key, value in os.environ.items() if key not in OVERRIDES}
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class TestProductionUnchanged(unittest.TestCase):
    """Without OPTIFEM_APPDATA the resolution order is exactly as before."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t214-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.common = self.tmp / "common"
        self.legacy = self.home / ".config" / "OptiFEM"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_snap_user_common_is_the_plugin_root(self):
        with clean_env(HOME=str(self.home), SNAP_USER_COMMON=str(self.common)):
            self.assertEqual(paraview.appdata_dir(), self.common)
            self.assertEqual(pv_vendor.appdata_dir(), self.common)
            self.assertEqual(paraview.config_paths(),
                             (self.common / "OptiFEM" / "config", self.legacy))
            self.assertEqual(apply_optimum.log_path(),
                             self.common / "OptiFEM" / "logs" / "apply_optimum.log")
            self.assertEqual(apply_optimum.backup_dir(),
                             self.common / "OptiFEM" / "backups")

    def test_appdata_keeps_snap_common_as_second_config(self):
        appdata = self.tmp / "appdata"
        with clean_env(HOME=str(self.home), APPDATA=str(appdata),
                       SNAP_USER_COMMON=str(self.common)):
            self.assertEqual(paraview.config_paths(),
                             (appdata / "OptiFEM" / "config",
                              self.common / "OptiFEM" / "config", self.legacy))


class TestOverride(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t214-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.root = self.tmp / "isolated"
        self.common = self.tmp / "common"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_override_pins_every_plugin_path(self):
        with clean_env(HOME=str(self.home), OPTIFEM_APPDATA=str(self.root),
                       SNAP_USER_COMMON=str(self.common)):
            self.assertEqual(paraview.appdata_dir(), self.root)
            self.assertEqual(pv_vendor.appdata_dir(), self.root)
            self.assertEqual(pv_vendor.config_path(),
                             self.root / "OptiFEM" / "config" / "paraview.json")
            paths = paraview.config_paths()
            self.assertEqual(paths[0], self.root / "OptiFEM" / "config")
            self.assertNotIn(self.common / "OptiFEM" / "config", paths)
            for binary in paraview.vendor_binaries():
                self.assertTrue(str(binary).startswith(str(self.root)), binary)
            self.assertEqual(apply_optimum.log_path(),
                             self.root / "OptiFEM" / "logs" / "apply_optimum.log")
            self.assertEqual(apply_optimum.backup_dir(),
                             self.root / "OptiFEM" / "backups")

    def test_log_event_writes_only_under_the_override(self):
        with clean_env(HOME=str(self.home), OPTIFEM_APPDATA=str(self.root),
                       SNAP_USER_COMMON=str(self.common)):
            apply_optimum.log_event("t214 probe")
        log = self.root / "OptiFEM" / "logs" / "apply_optimum.log"
        self.assertIn("t214 probe", log.read_text())
        self.assertFalse(self.common.exists())


class TestRunTestsIsolation(unittest.TestCase):
    def test_isolate_environment_sets_temp_paths_and_scrubs_tools(self):
        base = tempfile.mkdtemp(prefix="t214-base-")
        try:
            env = {"PARAVIEW_BIN": "/x/pvbatch", "APPDATA": "/real",
                   "OPTIFEM_FREECAD": "/x/freecad.cmd", "OPTIFEM_APPDATA": "/real",
                   "HOME": "/home/someone"}
            root = run_tests.isolate_environment(env, base=base)
            self.assertTrue(root.startswith(base))
            self.assertEqual(env["OPTIFEM_APPDATA"], os.path.join(root, "appdata"))
            self.assertTrue(os.path.isdir(env["OPTIFEM_APPDATA"]))
            for key in ("OPTIFEM_CONFIG_DIR", "OPTIFEM_LOG_DIR", "OPTIFEM_DB_PATH"):
                self.assertTrue(env[key].startswith(root), key)
            for key in ("PARAVIEW_BIN", "APPDATA", "OPTIFEM_FREECAD"):
                self.assertNotIn(key, env)
            self.assertEqual(env["HOME"], "/home/someone")
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_isolation_does_not_touch_the_process_env_when_given_a_dict(self):
        before = dict(os.environ)
        base = tempfile.mkdtemp(prefix="t214-base-")
        try:
            run_tests.isolate_environment({}, base=base)
        finally:
            shutil.rmtree(base, ignore_errors=True)
        self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
