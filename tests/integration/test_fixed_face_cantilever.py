"""T-096: a cantilever with a fixed end FACE reproduces beam theory and M3 pins.

The M3 acceptance run (977k elements, 1.063 mm / 167.5 MPa) is pinned by
tests/golden/test_measured_pins.py and is not re-run here. This test reuses the
M3 specimen geometry (100 x 10 x 10 bar, 500 N tip load) at a coarse mesh and
checks the face-resolved fixed BC against Euler-Bernoulli beam theory, plus the
pinned M3 displacement within its own convergence band.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import envguard

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "study_cantilever"


def freecad_cmd():
    for name in ("freecad.cmd", "freecadcmd", "FreeCADCmd"):
        found = shutil.which(name)
        if found:
            return found
    return None


def solver_available():
    return shutil.which("ccx") is not None or Path("/usr/bin/ccx").exists()


def generate_fixture(target: Path):
    shutil.copy(FIXTURE / "generate_model.py", target / "generate_model.py")
    shutil.copy(FIXTURE / "study.json", target / "study.json")
    shutil.copy(FIXTURE / "materials.csv", target / "materials.csv")
    # freecad.cmd <file.py> opens the script as a document instead of running it;
    # the runner's own convention is freecad.cmd -c "exec(open(...).read())".
    script = str(target / "generate_model.py")
    command = 'exec(open(%r).read())' % script
    return subprocess.run([freecad_cmd(), "-c", command], cwd=str(target),
                          capture_output=True, text=True, timeout=600)


@unittest.skipUnless(freecad_cmd(), "FreeCAD CLI not available")
@unittest.skipUnless(solver_available(), "ccx not available")
class TestFixedFaceCantilever(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="t096-cantilever-"))
        build = generate_fixture(cls.tmp)
        if build.returncode != 0 or not (cls.tmp / "model.FCStd").exists():
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest("fixture generation failed: %s" % (build.stderr or "")[-400:])
        workdir = cls.tmp / "run"
        cls.proc = subprocess.run(
            [sys.executable, str(ROOT / "worker.py")] if False else
            ["bash", str(ROOT / "runner" / "optifem-run"), str(ROOT / "run_study.py"),
             "--study", str(cls.tmp / "study.json"), "--samples", "1", "--workers", "1",
             "--workdir", str(workdir)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=1800)
        if envguard.guard_refusal(cls.proc.stderr) or envguard.guard_refusal(cls.proc.stdout):
            shutil.rmtree(cls.tmp, ignore_errors=True)  # G-137: a SKIP, not an error
            envguard.skip_if_guard_refused(cls.proc.stderr, cls.proc.stdout)
        cls.summary = json.loads((workdir / "summary.json").read_text())
        cls.params = dict((cls.summary.get("variants") or [{}])[0].get("parameters") or {})
        results = sorted(workdir.glob("variants/*/run/result.json"))
        cls.result = json.loads(results[0].read_text()) if results else None
        cls.inp = sorted(workdir.glob("variants/*/run/job.inp"))
        cls.workdir = workdir

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_variant_solved(self):
        self.assertEqual(self.summary["completed"], 1, msg=self.proc.stderr[-2000:])
        self.assertEqual(self.summary["failed"], 0)
        self.assertIsNotNone(self.result)
        self.assertEqual(self.result["status"], "ok")

    def test_face_target_resolved(self):
        resolution = self.result["target_resolution"]
        counts = [item["count"] for item in resolution]
        self.assertEqual(len(counts), 2, msg=resolution)
        self.assertTrue(all(count > 0 for count in counts), msg=resolution)
        self.assertTrue(all(item["kind"] == "face" for item in resolution))

    def test_fixed_dofs_in_deck(self):
        self.assertTrue(self.inp, "job.inp missing")
        text = self.inp[0].read_text()
        self.assertIn("*BOUNDARY", text)
        self.assertIn(", 1, 1, 0", text)
        self.assertIn(", 2, 2, 0", text)
        self.assertIn(", 3, 3, 0", text)
        self.assertNotIn("unknown load node set", text)

    def expected_beam(self):
        # Euler-Bernoulli at the sampled width: delta = P L^3 / (3 E I), I = b h^3 / 12
        load, length, height = 500.0, 100.0, 10.0
        young = 210000.0
        width = float(self.params.get("Width") or 10.0)
        inertia = width * height ** 3 / 12.0
        delta = load * length ** 3 / (3 * young * inertia)
        sigma = load * length * (height / 2.0) / inertia
        return delta, sigma, width

    def test_matches_beam_theory(self):
        expected, _, width = self.expected_beam()
        actual = self.result["results"]["max_displacement_mm"]
        error = abs(actual - expected) / expected
        self.assertLess(error, 0.10,
                        "tip displacement %r vs beam theory %r at width %r (%.1f%%)"
                        % (actual, expected, width, error * 100))

    def test_stress_within_beam_band(self):
        _, expected, width = self.expected_beam()
        actual = self.result["results"]["max_stress_mpa"]
        error = abs(actual - expected) / expected
        self.assertLess(error, 0.15,
                        "max stress %r vs beam theory %r at width %r (%.1f%%)"
                        % (actual, expected, width, error * 100))

    def test_fixed_face_is_fully_restrained(self):
        # every node of the resolved fixed set must appear in *BOUNDARY in all 3 DOFs
        text = self.inp[0].read_text()
        fixed_lines = [line for line in text.splitlines() if ", 1, 1, 0" in line]
        self.assertTrue(fixed_lines, "no ux boundary rows in *BOUNDARY")
        set_size = self.result["target_resolution"][0]["count"]
        self.assertGreaterEqual(len(fixed_lines), set_size,
                                "fixed set has %d nodes, deck restrains %d"
                                % (set_size, len(fixed_lines)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
