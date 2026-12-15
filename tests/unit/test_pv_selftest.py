"""T-191: the selftest probe runs from a file, parses rc/stdout, and never kills a group."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "Mod" / "OptiFEM" / "resources" / "pv_selftest.py"


def fake_pvbatch(directory, body):
    path = Path(directory) / "pvbatch"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


class TestProbe(unittest.TestCase):
    def run_probe(self, body, timeout="10"):
        tmp = Path(tempfile.mkdtemp(prefix="t191 with space "))
        binary = fake_pvbatch(tmp, body)
        out = tmp / "out.txt"
        err = tmp / "err.txt"
        result = tmp / "result.json"
        env = dict(os.environ)
        env.update({
            "OPTIFEM_CHECK_BIN": str(binary),
            "OPTIFEM_LIB": str(tmp / "lib"),
            "OPTIFEM_SCRIPT": str(tmp / "paraview_render.py"),
            "OPTIFEM_OUT": str(out),
            "OPTIFEM_ERR": str(err),
            "OPTIFEM_RESULT": str(result),
            "OPTIFEM_TIMEOUT": timeout,
        })
        proc = subprocess.run([sys.executable, str(PROBE)], env=env,
                              capture_output=True, text=True, timeout=30)
        data = json.loads(result.read_text())
        return proc, data, tmp

    def test_paths_with_spaces_and_success(self):
        proc, data, tmp = self.run_probe("echo SELFTEST_OK; exit 0")
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["rc"], 0)
        self.assertIn("SELFTEST_OK", data["stdout_tail"])
        self.assertIn(" ", str(tmp))

    def test_selftest_ok_with_nonzero_rc_is_not_ok(self):
        proc, data, _ = self.run_probe("echo SELFTEST_OK; exit 3")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(data["ok"])

    def test_missing_selftest_ok_is_not_ok(self):
        proc, data, _ = self.run_probe("echo ready; exit 0")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(data["ok"])
        self.assertIn("SELFTEST_OK", data["reason"])

    def test_timeout_kills_only_the_child_pid(self):
        proc, data, _ = self.run_probe("echo PV_OK; sleep 60", timeout="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(data["timed_out"])
        self.assertFalse(data["ok"])

    def test_probe_never_kills_a_group_or_exits_hard(self):
        source = PROBE.read_text(encoding="utf-8")
        self.assertNotIn("killpg", source)
        self.assertNotIn("os._exit", source)


if __name__ == "__main__":
    unittest.main()
