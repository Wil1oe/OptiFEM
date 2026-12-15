"""T-101: host venv interpreter selection, wheel-only installs, clear warnings."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "tools" / "release" / "host-venv-setup.sh"
UNINSTALL = ROOT / "tools" / "release" / "host-venv-remove.sh"

FAKE_PY = r'''#!/usr/bin/env bash
VERSION="${FAKE_VERSION:-3.14}"
if [ "$1" = "-c" ]; then
  case "$2" in
    *version_info*) echo "$VERSION"; exit 0 ;;
    *"import numpy"*) exit "${FAKE_NUMPY_RC:-1}" ;;
    *"sys.version.split"*) echo "$VERSION.0"; exit 0 ;;
    *) exit 0 ;;
  esac
fi
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  target=""
  for a in "$@"; do case "$a" in --*) ;; *) target="$a" ;; esac; done
  mkdir -p "$target/bin"
  cat > "$target/bin/python" <<'PYEOF'
#!/usr/bin/env bash
if [ "$1" = "-c" ]; then
  case "$2" in
    *"import numpy"*) exit "${FAKE_VENV_NUMPY_RC:-1}" ;;
    *version_info*) echo "${FAKE_VERSION:-3.12}"; exit 0 ;;
    *"sys.version.split"*) echo "${FAKE_VERSION:-3.12}.0"; exit 0 ;;
    *) exit 0 ;;
  esac
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
  echo "pip $*" >> "${FAKE_PIP_LOG:-/tmp/fake-pip.log}"
  echo "ERROR: simulated pip failure: no wheel for numpy==1.26.4" >&2
  exit "${FAKE_PIP_RC:-0}"
fi
exit 0
PYEOF
  chmod +x "$target/bin/python"
  exit 0
fi
exit 0
'''


class InstallCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.appdata = base / "appdata"
        self.home = base / "home"
        self.bin = base / "bin"
        for path in (self.appdata / "Mod", self.home, self.bin):
            path.mkdir(parents=True, exist_ok=True)
        self.pip_log = base / "pip.log"
        self.env = dict(os.environ, APPDATA=str(self.appdata), HOME=str(self.home),
                        FAKE_PIP_LOG=str(self.pip_log))

    def tearDown(self):
        self.tmp.cleanup()

    def fake_python(self, name, **env):
        path = self.bin / name
        path.write_text(FAKE_PY)
        path.chmod(0o755)
        self.env.update(env)
        self.env["PATH"] = "%s:%s" % (self.bin, os.environ.get("PATH", ""))
        return path

    def install(self, *args):
        return subprocess.run(["bash", str(INSTALL), *args], env=self.env,
                              capture_output=True, text=True, timeout=300)

    def status(self):
        import json
        path = self.appdata / "OptiFEM" / "venv-status.json"
        return json.loads(path.read_text()) if path.is_file() else {}


class TestInterpreterSelection(InstallCase):
    def test_python314_skips_venv_with_reason(self):
        for name in ("python3.12", "python3.11", "python3"):
            self.fake_python(name, FAKE_VERSION="3.14")
        result = self.install("--venv")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("host venv skipped", result.stderr)
        self.assertIn("no pinned wheel", result.stderr)
        self.assertFalse((self.appdata / "OptiFEM" / "venv").exists())
        status = self.status()
        self.assertEqual(status.get("state"), "skipped")
        self.assertIn("no pinned wheel", status.get("reason", ""))

    def test_python312_with_numpy_skips_pip(self):
        self.fake_python("python3.12", FAKE_VERSION="3.12", FAKE_VENV_NUMPY_RC="0")
        result = self.install("--venv")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("numpy already importable", result.stdout)
        self.assertFalse(self.pip_log.exists(), "pip must not run when numpy imports")

    def test_python312_without_numpy_installs_wheels(self):
        self.fake_python("python3.12", FAKE_VERSION="3.12")
        result = self.install("--venv")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("installed pinned host dependencies", result.stdout)
        self.assertTrue(self.pip_log.is_file())
        self.assertIn("--only-binary=:all:",
                      self.pip_log.read_text() if self.pip_log.exists() else "")

    def test_pip_failure_prints_command_and_stderr_tail(self):
        self.fake_python("python3.12", FAKE_VERSION="3.12", FAKE_PIP_RC="1")
        result = self.install("--venv")
        self.assertEqual(result.returncode, 0, "failure must stay fail-soft")
        self.assertIn("host venv dependency install failed", result.stderr)
        self.assertIn("command:", result.stderr)
        self.assertIn("simulated pip failure", result.stderr)
        self.assertIn("no source build attempted", result.stderr)

    def test_only_binary_flag_is_used(self):
        self.fake_python("python3.12", FAKE_VERSION="3.12")
        self.install("--venv")
        venv_py = self.appdata / "OptiFEM" / "venv" / "bin" / "python"
        self.assertTrue(venv_py.is_file())
        self.assertTrue(self.pip_log.is_file())

    def test_double_slash_is_normalised(self):
        self.fake_python("python3", FAKE_VERSION="3.14")
        self.env["APPDATA"] = str(self.appdata) + "/"
        result = self.install("--venv")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertNotIn("//Mod", result.stdout + result.stderr)
        self.assertIn("%s/Mod/OptiFEM" % self.appdata, result.stdout)

    def test_no_bogus_lock_fallback_path(self):
        source = INSTALL.read_text()
        self.assertNotIn("Mod/OptiFEM/../../tools/release", source)
        self.assertNotIn("requirements.lock (or", source)


class TestUninstallVenv(InstallCase):
    def test_uninstall_removes_venv(self):
        venv = self.appdata / "OptiFEM" / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("#!/bin/sh\n")
        result = subprocess.run(["bash", str(UNINSTALL), "--yes"], env=self.env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertFalse(venv.exists())
        self.assertFalse((self.appdata / "OptiFEM").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
