"""T-249 (G-135): no test may read or write the operator's real OptiFEM state.

tests/run_tests.py (and a direct unittest entry through tests/__init__.py)
points the settings file, the offload-agent spool, config, logs and app data
at a fresh temp folder unless the caller set them; the guard below fails if
anything in this run resolves inside the real app data's OptiFEM config or
agent spool, and the audit hook records any file access there.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

_spec = importlib.util.spec_from_file_location("run_tests_g135", ROOT / "tests" / "run_tests.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)


class TempCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="t249-iso-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = os.path.join(self.base, "home")
        self.common = os.path.join(self.home, "snap", "freecad", "common")
        os.makedirs(os.path.join(self.common, "OptiFEM", "config"))
        os.makedirs(os.path.join(self.common, "OptiFEM", "offload-agent"))


class TestIsolateEnvironment(TempCase):
    def test_settings_and_agent_spool_get_temp_paths(self):
        env = {"HOME": self.home}
        root = rt.isolate_environment(env, base=self.base)
        self.assertTrue(env["OPTIFEM_SETTINGS_FILE"].startswith(root))
        self.assertTrue(env["OPTIFEM_SETTINGS_FILE"].endswith("settings.json"))
        self.assertTrue(env["OPTIFEM_OFFLOAD_AGENT_DIR"].startswith(root))
        self.assertEqual(env[rt.ISOLATED_MARKER], root)
        for key in ("OPTIFEM_APPDATA", "OPTIFEM_CONFIG_DIR", "OPTIFEM_LOG_DIR",
                    "OPTIFEM_DB_PATH"):
            self.assertTrue(env[key].startswith(root), key)

    def test_caller_values_are_kept(self):
        mine = os.path.join(self.base, "mine")
        env = {"HOME": self.home,
               "OPTIFEM_SETTINGS_FILE": os.path.join(mine, "settings.json"),
               "OPTIFEM_OFFLOAD_AGENT_DIR": os.path.join(mine, "agent")}
        rt.isolate_environment(env, base=self.base)
        self.assertEqual(env["OPTIFEM_SETTINGS_FILE"], os.path.join(mine, "settings.json"))
        self.assertEqual(env["OPTIFEM_OFFLOAD_AGENT_DIR"], os.path.join(mine, "agent"))

    def test_caller_value_inside_the_operator_state_is_replaced(self):
        real_settings = os.path.join(self.common, "OptiFEM", "config", "settings.json")
        real_agent = os.path.join(self.common, "OptiFEM", "offload-agent")
        env = {"HOME": self.home, "OPTIFEM_SETTINGS_FILE": real_settings,
               "OPTIFEM_OFFLOAD_AGENT_DIR": real_agent}
        root = rt.isolate_environment(env, base=self.base)
        self.assertTrue(env["OPTIFEM_SETTINGS_FILE"].startswith(root))
        self.assertTrue(env["OPTIFEM_OFFLOAD_AGENT_DIR"].startswith(root))

    def test_operator_state_dirs_cover_snap_common_and_exported_appdata(self):
        exported = os.path.join(self.base, "exported")
        dirs = rt.operator_state_dirs({"HOME": self.home, "APPDATA": exported})
        real = os.path.realpath
        self.assertIn(real(os.path.join(self.common, "OptiFEM", "config")), dirs)
        self.assertIn(real(os.path.join(self.common, "OptiFEM", "offload-agent")), dirs)
        self.assertIn(os.path.join(real(exported), "OptiFEM", "config"), dirs)


class TestAuditHook(TempCase):
    def test_access_inside_the_operator_state_is_recorded_with_the_test(self):
        dirs = rt.operator_state_dirs({"HOME": self.home})
        audit = rt.OperatorStateAudit(dirs)
        audit.current = "tests.unit.x.Test.test_y"
        inside = os.path.join(self.common, "OptiFEM", "config", "settings.json")
        audit("open", (inside, "r", 0))
        audit("os.scandir", (os.path.join(self.common, "OptiFEM", "offload-agent"),))
        audit("open", (os.path.join(self.base, "elsewhere.json"), "w", 0))
        audit("open", (3, "r", 0))
        found = audit.take()
        self.assertEqual([item["event"] for item in found], ["open", "os.scandir"])
        self.assertEqual(found[0]["test"], "tests.unit.x.Test.test_y")
        self.assertEqual(audit.take(), [])

    def test_sibling_folders_are_not_operator_state(self):
        dirs = rt.operator_state_dirs({"HOME": self.home})
        self.assertFalse(rt.inside_any(os.path.join(self.common, "OptiFEM", "configx"), dirs))
        self.assertFalse(rt.inside_any(os.path.join(self.common, "Mod", "OptiFEM"), dirs))
        self.assertTrue(rt.inside_any(os.path.join(self.common, "OptiFEM", "config"), dirs))


class TestThisRunIsIsolated(unittest.TestCase):
    """The guard: in THIS run every OptiFEM user path resolves away from the
    operator's real OptiFEM config and agent spool."""

    def test_isolation_marker_is_set(self):
        self.assertTrue(os.environ.get(rt.ISOLATED_MARKER),
                        "tests must run through tests/run_tests.py or the tests package")

    def test_no_path_resolves_inside_the_operator_state(self):
        from OptiFEM.core import offload_ssh, paraview, paths, settings
        protected = rt.operator_state_dirs(dict(os.environ, OPTIFEM_APPDATA="",
                                                APPDATA=""))
        home = os.environ.get("SNAP_REAL_HOME") or os.path.expanduser("~")
        for root in (os.path.join(home, "snap", "freecad", "common"),
                     os.path.join(home, ".local", "share", "FreeCAD")):
            for parts in rt.OPERATOR_STATE_DIRS:
                protected.append(os.path.realpath(os.path.join(root, *parts)))
        resolved = {
            "settings_path": settings.settings_path(),
            "agent_dir": offload_ssh.agent_dir(),
            "config_dir": paths.config_dir(),
            "log_dir": paths.log_dir(),
            "database_path": paths.database_path(),
            "appdata_config": paraview.appdata_dir() / "OptiFEM" / "config",
        }
        for name, path in resolved.items():
            self.assertFalse(rt.inside_any(str(path), protected),
                             "%s resolves inside the operator's OptiFEM state: %s"
                             % (name, path))
        for directory in paraview.config_paths()[:1]:
            self.assertFalse(rt.inside_any(str(directory), protected), directory)


if __name__ == "__main__":
    unittest.main(verbosity=2)
