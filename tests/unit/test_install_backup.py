"""T-100: backups stay outside Mod and the toolbar has one button per tab."""

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "tools" / "release" / "host-venv-setup.sh"
UNINSTALL = ROOT / "tools" / "release" / "host-venv-remove.sh"
ADDON = ROOT / "Mod" / "OptiFEM"

for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def tree(appdata: Path):
    return {
        "mod": sorted(p.name for p in (appdata / "Mod").iterdir()) if (appdata / "Mod").is_dir() else [],
        "backups": sorted(p.name for p in (appdata / "OptiFEM" / "backups").iterdir())
        if (appdata / "OptiFEM" / "backups").is_dir() else [],
    }


class TestInstallBackup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.appdata = Path(self.tmp.name) / "appdata"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        (self.appdata / "Mod" / "OptiFEM").mkdir(parents=True)
        (self.appdata / "Mod" / "OptiFEM" / "package.xml").write_text("<old/>")
        stale = self.appdata / "Mod" / "OptiFEM.backup"
        stale.mkdir()
        (stale / "InitGui.py").write_text("from OptiFEM.commands.base import PlaceholderCommand\n")
        foreign = self.appdata / "Mod" / "OtherAddon"
        foreign.mkdir()
        (foreign / "package.xml").write_text("<foreign/>")

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, script, *args):
        env = dict(os.environ, APPDATA=str(self.appdata), HOME=str(self.home))
        return subprocess.run(["bash", str(script), *args], env=env,
                              capture_output=True, text=True, timeout=300)

    def test_install_moves_backup_out_of_mod(self):
        result = self.run_script(INSTALL, "--no-venv")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        names = tree(self.appdata)["mod"]
        self.assertEqual(names.count("OptiFEM"), 1, names)
        self.assertFalse([name for name in names if name.startswith("OptiFEM.backup")], names)
        self.assertIn("OtherAddon", names)
        backups = tree(self.appdata)["backups"]
        self.assertTrue(any(name.startswith("OptiFEM-") for name in backups), backups)
        self.assertTrue(any(name.startswith("OptiFEM.backup-") for name in backups), backups)
        self.assertIn("moved stale backup:", result.stdout)
        self.assertIn("backup:", result.stdout)
        self.assertIn("one OptiFEM directory in Mod", result.stdout)

    def test_installed_package_imports_cleanly(self):
        self.run_script(INSTALL, "--no-venv")
        target = self.appdata / "Mod" / "OptiFEM"
        probe = (
            "import sys\n"
            # FreeCAD preloads the system addon, so a preloaded OptiFEM would
            # shadow the freshly installed copy on sys.path (T-150).
            "sys.path.insert(0, %r)\n"
            "for name in [n for n in list(sys.modules)\n"
            "             if n == 'OptiFEM' or n.startswith('OptiFEM.')]:\n"
            "    del sys.modules[name]\n"
            "import OptiFEM.commands.base as base\n"
            "assert 'PlaceholderCommand' not in dir(base), (\n"
            "    'PlaceholderCommand still exported by ' + base.__file__)\n"
            "import OptiFEM.commands.panel_command as pc\n"
            "print('clean', base.__file__, pc.__file__)\n"
            % str(target.parent))
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("clean", result.stdout)
        self.assertNotIn("PlaceholderCommand", result.stderr)

    def test_toolbar_has_five_unique_tabs(self):
        from OptiFEM.ui import model
        source = (ROOT / "Mod" / "OptiFEM" / "ui" / "docks.py").read_text()
        titles = None
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and any(
                    getattr(target, "id", "") == "TITLES" for target in node.targets):
                titles = ast.literal_eval(node.value)
        self.assertEqual(len(model.PANEL_TABS), 5, model.PANEL_TABS)
        # T-154: Run and Constraints are dock tabs too, so the dock has seven.
        order = ("study", "run", "parameters", "parts", "loads", "contacts",
                 "constraints")
        shown = [titles[key] for key in order]
        self.assertEqual(len(shown), len(set(shown)), "tab titles must be unique")
        self.assertIn("Loads", shown)
        self.assertNotIn("Loads & Constraints", shown)
        self.assertIn("Constraints && Limits", shown)
        self.assertEqual(shown.count("Constraints && Limits"), 1)

    def test_one_toolbar_button_per_tab(self):
        # T-154: the toolbar used to add both the panel command and the spec
        # command for a tab (two Loads/Contacts buttons). InitGui now keeps one
        # command per tab and Constraints owns the constraints tab.
        init = (ROOT / "Mod" / "OptiFEM" / "InitGui.py").read_text()
        self.assertIn("button_by_tab", init)
        self.assertNotIn("covered = {", init)
        from OptiFEM.commands.panel_command import PANEL_ACTIONS
        self.assertEqual(PANEL_ACTIONS["OptiFEM_EditConstraints"][0], "constraints")
        tabs = [value[0] for value in PANEL_ACTIONS.values()]
        self.assertEqual(len(tabs), len(set(tabs)), tabs)

    def test_uninstall_removes_backup_and_keeps_foreign(self):
        self.run_script(INSTALL, "--no-venv")
        (self.appdata / "Mod" / "OptiFEM.backup").mkdir(exist_ok=True)
        result = self.run_script(UNINSTALL, "--yes")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        names = tree(self.appdata)["mod"]
        self.assertNotIn("OptiFEM", names)
        self.assertFalse([name for name in names if name.startswith("OptiFEM.backup")], names)
        self.assertIn("OtherAddon", names)
        self.assertFalse((self.appdata / "OptiFEM").exists())


class TestInstallDryRun(unittest.TestCase):
    def test_dry_run_prints_backup_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdata = Path(tmp) / "appdata"
            (appdata / "Mod" / "OptiFEM").mkdir(parents=True)
            (appdata / "Mod" / "OptiFEM.backup").mkdir()
            env = dict(os.environ, APPDATA=str(appdata), HOME=tmp)
            result = subprocess.run(["bash", str(INSTALL), "--dry-run"], env=env,
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0)
            self.assertIn("would back up", result.stdout)
            self.assertIn("would move stale backup", result.stdout)
            self.assertTrue((appdata / "Mod" / "OptiFEM").is_dir(), "dry-run must not modify")
            self.assertTrue((appdata / "Mod" / "OptiFEM.backup").is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
