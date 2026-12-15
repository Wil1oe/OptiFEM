"""T-097: a sketch-constraint study runs one variant through the shipped runner.

Self-contained: generates its own model.FCStd (box + sketch with two dimensional
constraints), then runs a 1-variant pilot whose parameters bind those constraints
and a property.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests import envguard

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "study_sketch"


def freecad_cmd():
    for name in ("freecad.cmd", "freecadcmd", "FreeCADCmd"):
        found = shutil.which(name)
        if found:
            return found
    return None


def solver_available():
    return shutil.which("ccx") is not None or Path("/usr/bin/ccx").exists()


@unittest.skipUnless(freecad_cmd(), "FreeCAD CLI not available")
@unittest.skipUnless(solver_available(), "ccx not available")
class TestConstraintBindingPilot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="t097-sketch-"))
        for name in ("generate_model.py", "study.json", "materials.csv"):
            shutil.copy(FIXTURE / name, cls.tmp / name)
        build = subprocess.run(
            [freecad_cmd(), "-c",
             "exec(open(%r).read())" % str(cls.tmp / "generate_model.py")],
            cwd=str(cls.tmp), capture_output=True, text=True, timeout=600)
        if build.returncode != 0 or not (cls.tmp / "model.FCStd").exists():
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest("fixture generation failed: %s" % (build.stderr or "")[-300:])
        workdir = cls.tmp / "run"
        cls.proc = subprocess.run(
            ["bash", str(ROOT / "runner" / "optifem-run"), str(ROOT / "run_study.py"),
             "--study", str(cls.tmp / "study.json"), "--samples", "1", "--workers", "1",
             "--workdir", str(workdir)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=1200)
        if envguard.guard_refusal(cls.proc.stderr) or envguard.guard_refusal(cls.proc.stdout):
            shutil.rmtree(cls.tmp, ignore_errors=True)  # G-137: a SKIP, not an error
            envguard.skip_if_guard_refused(cls.proc.stderr, cls.proc.stdout)
        cls.summary = json.loads((workdir / "summary.json").read_text())
        results = sorted(workdir.glob("variants/*/run/result.json"))
        cls.result = json.loads(results[0].read_text()) if results else None

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_pilot_runs_one_variant(self):
        self.assertEqual(self.summary["completed"], 1, msg=self.proc.stderr[-1500:])
        self.assertEqual(self.summary["failed"], 0)
        self.assertIsNotNone(self.result)
        self.assertEqual(self.result["status"], "ok")

    def test_both_bindings_applied(self):
        params = self.summary["variants"][0]["parameters"]
        self.assertEqual(sorted(params), ["Bamboo_OD", "Bamboo_Wall_Thickness"])
        for value in params.values():
            self.assertIsInstance(value, float)

    def test_stale_constraint_key_is_still_accepted(self):
        # A study saved with the legacy "index" key must not fail the launch.
        study = json.loads((FIXTURE / "study.json").read_text())
        study["parameters"][0]["binding"] = {"kind": "constraint", "sketch": "Sketch",
                                             "index": 0}
        path = self.tmp / "study_legacy.json"
        path.write_text(json.dumps(study))
        workdir = self.tmp / "legacy"
        proc = subprocess.run(
            ["bash", str(ROOT / "runner" / "optifem-run"), str(ROOT / "run_study.py"),
             "--study", str(path), "--samples", "1", "--workers", "1",
             "--workdir", str(workdir)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=1200)
        summary = json.loads((workdir / "summary.json").read_text())
        self.assertEqual(summary["completed"], 1, msg=proc.stderr[-1000:])

    def test_missing_constraint_index_is_a_p010(self):
        study = json.loads((FIXTURE / "study.json").read_text())
        study["parameters"][0]["binding"] = {"kind": "constraint", "sketch": "Sketch"}
        path = self.tmp / "study_bad.json"
        path.write_text(json.dumps(study))
        proc = subprocess.run(
            ["bash", str(ROOT / "runner" / "optifem-run"), str(ROOT / "run_study.py"),
             "--study", str(path), "--samples", "1", "--workers", "1",
             "--workdir", str(self.tmp / "bad")],
            cwd=str(ROOT), capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("P010", proc.stderr)
        self.assertIn("Bamboo_OD", proc.stderr)
        self.assertIn("constraint_index", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
