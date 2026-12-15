"""S7i: host-venv hybrid (install, wrapper, doctor) — offline, no network."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "tools" / "release" / "host-venv-setup.sh"
WRAPPER = ROOT / "runner" / "optifem-host"
DOCTOR = ROOT / "tools" / "optifem-doctor.py"
# Host tooling must use the host interpreter, never FreeCAD's embedded one.
PY = shutil.which("python3") or sys.executable


def have_venv():
    try:
        out = subprocess.run([PY, "-m", "venv", "--help"], capture_output=True,
                             text=True, timeout=30)
    except Exception:
        return False
    return out.returncode == 0


HAS_VENV = have_venv()


def host_env():
    """The caller's env minus interpreter injection (T-214).

    The FreeCAD snap exports PYTHONPATH with its own site-packages (numpy
    included); inherited by a --without-pip venv it makes every module look
    installed. A host shell has neither variable, so drop them.
    """
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    return env
SUPPORTED_HOST_PY = any(shutil.which(name) for name in ("python3.11", "python3.12"))


class HostCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.home = self.dir / "home"
        self.appdata = self.dir / "appdata"
        self.home.mkdir()
        self.appdata.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, extra=None):
        env = host_env()
        env.update({"HOME": str(self.home), "APPDATA": str(self.appdata),
                    "PIP_NO_INDEX": "1", "PIP_RETRIES": "0"})
        env.update(extra or {})
        return env

    def install(self, *args):
        return subprocess.run(["bash", str(INSTALL), *args],
                              capture_output=True, text=True, timeout=300,
                              env=self.env())

    def make_venv(self):
        target = self.appdata / "OptiFEM" / "venv"
        target.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run([PY, "-m", "venv", "--without-pip", str(target)],
                              capture_output=True, text=True, timeout=180,
                              env=host_env())
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        return target


@unittest.skipUnless(HAS_VENV, "python3 -m venv unavailable")
class TestInstaller(HostCase):
    @unittest.skipUnless(SUPPORTED_HOST_PY,
                         "no 3.11/3.12 interpreter; installer correctly skips the venv")
    def test_fail_soft_without_pip_or_network(self):
        proc = self.install("--venv")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertIn("WARN", proc.stderr + proc.stdout)
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())
        self.assertTrue((self.appdata / "OptiFEM" / "venv" / "bin" / "python").is_file())

    def test_require_venv_is_fatal_with_exact_command(self):
        proc = self.install("--venv", "--require-venv")
        self.assertEqual(proc.returncode, 3, proc.stderr[-2000:])
        self.assertIn("--require-venv: command failed", proc.stderr)
        # The failing command is either the venv creation (no ensurepip on this
        # host) or the pip install; both are printed with their arguments.
        self.assertRegex(proc.stderr,
                         r"command failed: .*(venv|pip install|"
                         r"no 3\.11/3\.12 interpreter found)")

    def test_no_venv_skips_creation(self):
        proc = self.install("--no-venv")
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertFalse((self.appdata / "OptiFEM" / "venv").exists())
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())

    def test_stdlib_only_venv_creation(self):
        target = self.dir / "stdlib-venv"
        proc = subprocess.run([PY, "-m", "venv", "--without-pip", str(target)],
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        self.assertTrue((target / "bin" / "python").is_file())


@unittest.skipUnless(HAS_VENV, "python3 -m venv unavailable")
class TestWrapper(HostCase):
    def run_wrapper(self, code):
        return subprocess.run(["bash", str(WRAPPER), "-c", code],
                              capture_output=True, text=True, timeout=120,
                              env=self.env())

    def test_falls_back_to_system_python_without_venv(self):
        proc = self.run_wrapper("import sys;print(sys.prefix)")
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        self.assertFalse(proc.stdout.strip().startswith(str(self.appdata / "OptiFEM" / "venv")))

    def test_selects_venv_when_present(self):
        venv = self.make_venv()
        proc = self.run_wrapper("import sys;print(sys.prefix)")
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        self.assertEqual(proc.stdout.strip(), str(venv))


class TestDoctor(HostCase):
    def doctor(self, *args):
        return subprocess.run([PY, str(DOCTOR), *args], capture_output=True,
                              text=True, timeout=120, env=self.env())

    def test_reports_host_and_missing_venv(self):
        proc = self.doctor()
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        self.assertIn("host python", proc.stdout)
        self.assertIn("venv        : absent", proc.stdout)
        self.assertIn("WARN", proc.stdout)

    def test_require_venv_fails_without_venv(self):
        proc = self.doctor("--require-venv")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    @unittest.skipUnless(HAS_VENV, "python3 -m venv unavailable")
    def test_reports_missing_module_and_fix(self):
        self.make_venv()
        proc = self.doctor()
        self.assertEqual(proc.returncode, 0, proc.stderr[-1000:])
        self.assertIn("numpy", proc.stdout)
        self.assertIn("not installed", proc.stdout)
        self.assertIn("FIX :", proc.stdout)

    @unittest.skipUnless(HAS_VENV, "python3 -m venv unavailable")
    def test_require_venv_fails_when_module_missing(self):
        self.make_venv()
        proc = self.doctor("--require-venv")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
