"""T-249 (G-122): install.sh adds the "OptiFEM offload agent" launcher.

Default install: ~/.local/share/applications/optifem-offload-agent.desktop
(Terminal=true, Exec=python3 <installed addon>/cli/run_study.py
--offload-agent); no systemd unit and no autostart. Autostart is opt-in with
--offload-agent-autostart=yes and removed with =no; uninstall.sh removes
both, but only files carrying OptiFEM's marker. Every run uses a temporary
HOME and APPDATA with --paraview=no --tex=no (nothing is downloaded).
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install.sh"
UNINSTALL = ROOT / "uninstall.sh"
NAME = "optifem-offload-agent.desktop"
MARKER = "X-OptiFEM-Launcher=offload-agent"


def desktop(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line and not line.startswith("["):
            key, value = line.split("=", 1)
            values[key] = value
    return values


class LauncherCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t249-launcher-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home = self.tmp / "home"
        self.appdata = self.tmp / "appdata"
        self.home.mkdir()
        (self.appdata / "Mod").mkdir(parents=True)
        self.launcher = self.home / ".local" / "share" / "applications" / NAME
        self.autostart = self.home / ".config" / "autostart" / NAME
        # install.sh checks 3 GB free with df; df reports 0 inside the snap,
        # so a fake df on PATH answers for the temp folder (hermetic).
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        df = self.bin / "df"
        df.write_text("#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
                      "echo 'fake 104857600 0 104857600 0% /'\n")
        df.chmod(0o755)

    def env(self):
        env = dict(os.environ, HOME=str(self.home), APPDATA=str(self.appdata))
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
        for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "OPTIFEM_PARAVIEW",
                    "OPTIFEM_TEX"):
            env.pop(key, None)
        return env

    def run_script(self, script, *args):
        proc = subprocess.run(["bash", str(script), *args], env=self.env(),
                              capture_output=True, text=True, timeout=300,
                              stdin=subprocess.DEVNULL)
        return proc

    def install(self, *args):
        proc = self.run_script(INSTALL, "--paraview=no", "--tex=no", *args)
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr[-2000:])
        return proc


class TestInstallLauncher(LauncherCase):
    def test_default_install_writes_the_launcher_and_no_autostart(self):
        proc = self.install()
        self.assertTrue(self.launcher.is_file(), proc.stdout)
        values = desktop(self.launcher)
        script = self.appdata / "Mod" / "OptiFEM" / "cli" / "run_study.py"
        self.assertTrue(script.is_file())
        self.assertEqual(values["Name"], "OptiFEM offload agent")
        self.assertEqual(values["Type"], "Application")
        self.assertEqual(values["Terminal"], "true")
        self.assertEqual(values["Exec"], "python3 %s --offload-agent" % script)
        self.assertIn(MARKER, self.launcher.read_text().splitlines())
        self.assertFalse(self.autostart.exists())
        self.assertFalse((self.home / ".config" / "systemd").exists())
        self.assertIn("offload agent launcher: %s" % self.launcher, proc.stdout)
        self.assertIn("offload agent autostart: off", proc.stdout)

    def test_launcher_follows_a_reinstall(self):
        self.install()
        first = self.launcher.read_text()
        self.install()
        self.assertEqual(self.launcher.read_text(), first)

    def test_autostart_is_opt_in_and_can_be_removed(self):
        proc = self.install("--offload-agent-autostart=yes")
        self.assertTrue(self.autostart.is_file(), proc.stdout)
        values = desktop(self.autostart)
        self.assertEqual(values["Terminal"], "true")
        self.assertTrue(values["Exec"].endswith("cli/run_study.py --offload-agent"))
        self.assertEqual(values.get("X-GNOME-Autostart-enabled"), "true")
        # A plain reinstall keeps the operator's choice and says so.
        proc = self.install()
        self.assertTrue(self.autostart.is_file())
        self.assertIn("kept existing", proc.stdout)
        proc = self.install("--offload-agent-autostart=no")
        self.assertFalse(self.autostart.exists())
        self.assertIn("autostart: off (removed", proc.stdout)

    def test_unknown_autostart_value_is_refused(self):
        proc = self.run_script(INSTALL, "--offload-agent-autostart=maybe")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(self.launcher.exists())

    def test_dry_run_writes_nothing(self):
        proc = self.run_script(INSTALL, "--dry-run", "--offload-agent-autostart=yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("would write the offload agent launcher", proc.stdout)
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.autostart.exists())

    def test_path_with_spaces_is_quoted(self):
        self.appdata = self.tmp / "app data"
        (self.appdata / "Mod").mkdir(parents=True)
        self.install()
        script = self.appdata / "Mod" / "OptiFEM" / "cli" / "run_study.py"
        self.assertEqual(desktop(self.launcher)["Exec"],
                         'python3 "%s" --offload-agent' % script)


class TestUninstallLauncher(LauncherCase):
    def test_uninstall_removes_launcher_and_autostart(self):
        self.install("--offload-agent-autostart=yes")
        proc = self.run_script(UNINSTALL, "--yes", "--remove-paraview=no",
                               "--remove-tex=no")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.autostart.exists())
        self.assertIn("removed %s" % self.launcher, proc.stdout)

    def test_dry_run_lists_without_removing(self):
        self.install()
        proc = self.run_script(UNINSTALL, "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("would remove %s" % self.launcher, proc.stdout)
        self.assertTrue(self.launcher.is_file())

    def test_foreign_file_with_the_same_name_is_kept(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("[Desktop Entry]\nName=Someone else's\n")
        proc = self.run_script(UNINSTALL, "--yes", "--remove-paraview=no",
                               "--remove-tex=no")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.launcher.is_file())
        self.assertIn("kept %s (not written by OptiFEM)" % self.launcher, proc.stdout)


class TestNoSystemdUnit(unittest.TestCase):
    def test_install_writes_no_systemd_unit(self):
        text = INSTALL.read_text()
        self.assertNotIn("systemctl", text)
        self.assertNotIn(".config/systemd", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
