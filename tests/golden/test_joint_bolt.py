"""T-255 golden/acceptance: a bolt with a real pretension, through study.json and the CLI.

Two 50 x 40 x 8 mm plates stacked, an 11 mm hole, one M10 bolt (tests/fixtures/joint_bolt).
The study declares the bolt in study.json ("bolts"); run_study.py solves one variant and the
test gates on the worker result:

  both modes   the bolt force (printed reaction total across the bolt, not the applied
               load) is within 5 % of the 20 200 N preload;
  solid mode   the shank is cut and tied by MPCs (core.fasteners.split_cut); the bolt part's
               M1 smoothed stress equals the closed form F / (pi d^2 / 4) = 257.2 MPa
               within 6 %. Measured +4.1 .. +4.6 % at 3, 2.5, 2 mm (and +3.6 % at 1.5 mm
               with a side load): converged, not a mesh artefact. The bias is the
               selection (M1 is the maximum nodal value over the kept nodes, the mean axial
               stress is +2 % at 1.5 mm) plus the faceted cross-section of linear tets.
  both modes   (T-257) the reported force is SIGNED, tension positive: it must be > 0.
  limitation   the preload is force-controlled; the force stays at the preload under the
               external load (relative_change_final), it does not rise. This suite cannot
               and does not check a bolt-load-factor increase or joint separation.
  beam mode    the bolt is a beam between the two bearing planes; the plates' M1 (the
               bearing zone itself is excluded by M1) is positive and below the mean
               bearing pressure F / annulus = 92 MPa, the von Mises bound of a pressure
               on a confined face.

Self-contained like test_curved_face_solve: the model is built in a fresh FreeCAD, nothing
is read from a campaign.
"""

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import envguard

ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT, ROOT / "Mod"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
FIXTURE = ROOT / "tests" / "fixtures" / "joint_bolt"

PRELOAD_N = 20200.0
DIAMETER = 10.0
FORCE_TOLERANCE = 0.05
SHANK_AREA = math.pi * DIAMETER ** 2 / 4.0
SHANK_STRESS = PRELOAD_N / SHANK_AREA
M1_TOLERANCE = 0.06
BEARING_AREA = math.pi / 4.0 * (20.0 ** 2 - 11.0 ** 2)
BEARING_PRESSURE = PRELOAD_N / BEARING_AREA

GENERATE = '''
import sys
# the FreeCAD snap loads its own installed OptiFEM: the repo copy must win
for _name in [n for n in sys.modules if n == "OptiFEM" or n.startswith("OptiFEM.")]:
    del sys.modules[_name]
sys.path[:0] = [%(mod)r, %(fixture)r]
import build_joint_bolt
build_joint_bolt.build(%(path)r, solid_bolt=%(solid)r)
print("built", %(path)r)
'''

# M1 in a fresh FreeCAD process: the snap's FreeCAD loads its own installed OptiFEM first, and
# this process may hold it (or another copy) in sys.modules.
M1_SCRIPT = '''
import json, sys
for _name in [n for n in sys.modules if n == "OptiFEM" or n.startswith("OptiFEM.")]:
    del sys.modules[_name]
sys.path.insert(0, %(mod)r)
from OptiFEM.core import stress_measure
check = stress_measure.compute_files(%(inp)r, %(frd)r)
rows = {name: row.get("m1_mpa") for name, row in (check or {}).get("parts", {}).items()}
open(%(out)r, "w").write(json.dumps(rows))
'''

MATERIALS = ("# optifem-units: stress=MPa density=kg/m3\n"
             "name,E,nu,density,yield\n"
             "Steel,210000,0.3,7850,250\n"
             "BoltSteel,200000,0.3,7850,450\n")


def freecad_cmd():
    for name in ("freecad.cmd", "freecadcmd", "FreeCADCmd"):
        found = shutil.which(name)
        if found:
            return found
    return None


def solver_available():
    return shutil.which("ccx") is not None or Path("/usr/bin/ccx").exists()


def study_dict(mode, size):
    parts = [{"name": "Plate_Lower", "role": "structure", "material": "Steel",
              "mesh": {"size": size, "order": 1}},
             {"name": "Plate_Upper", "role": "structure", "material": "Steel",
              "mesh": {"size": size, "order": 1}}]
    pairs = [{"a": "Plate_Lower", "b": "Plate_Upper", "type": "tie"}]
    bolt = {"name": "B1", "mode": mode, "diameter": DIAMETER, "washer_diameter": 20.0,
            "hole_diameter": 11.0, "preload_N": PRELOAD_N, "material": "BoltSteel",
            "axis": [0, 0, -1], "position": [0, 0, 16]}
    if mode == "solid":
        parts.append({"name": "Bolt", "role": "structure", "material": "BoltSteel",
                      "mesh": {"size": size, "order": 1}})
        pairs += [{"a": "Bolt", "b": "Plate_Upper", "type": "tie"},
                  {"a": "Bolt", "b": "Plate_Lower", "type": "tie"}]
        bolt["part"] = "Bolt"
    else:
        bolt["bearing_parts"] = ["Plate_Lower", "Plate_Upper"]
    return {
        "schema": "optifem/study/v1", "name": "joint_bolt_" + mode,
        "base_document": "model.FCStd",
        "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
        "parameters": [{"id": "Knob", "label": "dummy knob (run_study needs one sampled parameter)",
                        "type": "continuous", "min": 1.0, "max": 2.0, "unit": "", "active": True,
                        "binding": {"kind": "property", "object": "Plate_Upper",
                                    "property": "Knob"}}],
        "couplings": [], "parts": parts,
        "materials_file": "materials.csv",
        "loads": [{"id": "FIX1", "name": "end", "type": "fixed",
                   "target": {"kind": "box", "part": "Plate_Lower",
                              "box": {"x": [-25.1, -24.9], "y": [-21, 21], "z": [-1, 17]}},
                   "dof": ["ux", "uy", "uz"], "value": 0.0}],
        "bolts": [bolt], "contacts": {"pairs": pairs, "overrides": []},
        "constraints": [], "objective": {}, "solver": {"timeout_s": 900},
        "optimization": {}, "output": {},
        "material": {"name": "Steel", "E": 210000, "nu": 0.3, "density": 7.85e-9},
        "mesh": {"size": size, "order": 1}, "reaction_node_set": "",
    }


@unittest.skipUnless(freecad_cmd(), "FreeCAD CLI not available")
@unittest.skipUnless(solver_available(), "ccx not available")
class JointBoltBase:
    mode = None
    size = 3.0

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="t255-%s-" % cls.mode))
        build = cls.tmp / "build.py"
        build.write_text(GENERATE % {"mod": str(ROOT / "Mod"), "fixture": str(FIXTURE),
                                     "path": str(cls.tmp / "model.FCStd"),
                                     "solid": cls.mode == "solid"})
        proc = subprocess.run([freecad_cmd(), "-c", "exec(open(%r).read())" % str(build)],
                              cwd=str(cls.tmp), capture_output=True, text=True, timeout=600)
        if not (cls.tmp / "model.FCStd").is_file():
            raise RuntimeError("fixture build failed: %s" % (proc.stderr or proc.stdout)[-800:])
        (cls.tmp / "materials.csv").write_text(MATERIALS)
        (cls.tmp / "study.json").write_text(json.dumps(study_dict(cls.mode, cls.size), indent=2))
        workdir = cls.tmp / "run"
        cls.proc = subprocess.run(
            ["bash", str(ROOT / "runner" / "optifem-run"), str(ROOT / "run_study.py"),
             "--study", str(cls.tmp / "study.json"), "--samples", "1", "--workers", "1",
             "--workdir", str(workdir)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=1800)
        if envguard.guard_refusal(cls.proc.stderr) or envguard.guard_refusal(cls.proc.stdout):
            shutil.rmtree(cls.tmp, ignore_errors=True)
            envguard.skip_if_guard_refused(cls.proc.stderr, cls.proc.stdout)
        found = sorted(workdir.glob("variants/*/run/result.json"))
        cls.payload = json.loads(found[0].read_text()) if found else None
        cls.results = (cls.payload or {}).get("results") or {}
        cls.run_dir = found[0].parent if found else None

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def m1(self, part):
        out = self.run_dir / "m1_parts.json"
        if not out.is_file():
            script = self.tmp / "m1.py"
            script.write_text(M1_SCRIPT % {"mod": str(ROOT / "Mod"), "inp": str(self.run_dir / "job.inp"),
                                           "frd": str(self.run_dir / "job.frd"), "out": str(out)})
            subprocess.run([freecad_cmd(), "-c", "exec(open(%r).read())" % str(script)],
                           cwd=str(self.tmp), capture_output=True, text=True, timeout=600)
        self.assertTrue(out.is_file(), "M1 could not be evaluated on job.inp/job.frd")
        return json.loads(out.read_text())[part]

    def test_the_run_solved_through_the_cli(self):
        self.assertEqual(self.proc.returncode, 0, (self.proc.stderr or "")[-1500:])
        self.assertIsNotNone(self.payload, "the CLI left no result.json")
        self.assertEqual(self.payload.get("status", "ok"), "ok")

    def test_bolt_force_within_5_percent_of_the_preload(self):
        bolt = self.results.get("bolt")
        self.assertIsNotNone(bolt, "result.json has no bolt block (study.json bolts not wired?)")
        self.assertEqual(bolt["mode"], self.mode)
        self.assertEqual(bolt["preload_N"], PRELOAD_N)
        self.assertLessEqual(abs(bolt["force_N"] - PRELOAD_N) / PRELOAD_N, FORCE_TOLERANCE,
                             "bolt force %.1f N vs %.1f N" % (bolt["force_N"], PRELOAD_N))
        self.assertLessEqual(bolt["relative_change_final"], FORCE_TOLERANCE)
        # T-257: the force is signed, tension positive (a clamping preload is tension).
        # A tension/compression flip would read negative here (and fail the 5 % check
        # above), not be hidden by an absolute value.
        self.assertGreater(bolt["force_N"], 0.0)
        self.assertGreater(bolt["force_after_preload_N"], 0.0)
        self.assertGreater(bolt["force_final_N"], 0.0)
        self.assertEqual(self.results["bolt_force_N"], bolt["force_N"])
        self.assertLessEqual(self.results["checks"]["bolt_force_N"]["relative_error"],
                             FORCE_TOLERANCE)


class TestSolidBolt(JointBoltBase, unittest.TestCase):
    mode = "solid"

    def test_deck_carries_the_cut_and_its_mpcs(self):
        inp = (self.run_dir / "job.inp").read_text()
        self.assertIn("*EQUATION", inp)
        self.assertIn("BOLT_CUT_B", inp)
        self.assertNotIn("*PRE-TENSION SECTION", inp)

    def test_shank_m1_equals_force_over_shank_area(self):
        value = self.m1("Bolt")
        self.assertLessEqual(abs(value - SHANK_STRESS) / SHANK_STRESS, M1_TOLERANCE,
                             "bolt M1 %.1f MPa vs F/A %.1f MPa" % (value, SHANK_STRESS))


class TestBeamBolt(JointBoltBase, unittest.TestCase):
    mode = "beam"

    def test_deck_carries_the_beam(self):
        inp = (self.run_dir / "job.inp").read_text()
        self.assertIn("*PRE-TENSION SECTION, ELEMENT=", inp)
        self.assertIn("SECTION=CIRC", inp)

    def test_plate_m1_is_below_the_bearing_pressure(self):
        for part in ("Plate_Lower", "Plate_Upper"):
            value = self.m1(part)
            self.assertGreater(value, 0.0)
            self.assertLess(value, BEARING_PRESSURE, "%s M1 %.1f MPa" % (part, value))


# ---------------------------------------------------------------- old joint_baseline (T-257)
# The old fixture's model.FCStd is not in the repo; this builds the same geometry (two
# 120 x 60 x 8 plates at z 0..8 and 10..18, a bolt compound of two r = 6 cylinders at
# (60, 30), z 0..9 and 9..18; verified against the T-255 evidence copy of the model).
OLD_FIXTURE = ROOT / "tests" / "fixtures" / "joint_baseline"
OLD_MODEL = '''
import FreeCAD, Part
doc = FreeCAD.newDocument("joint_baseline")
def feature(name, shape):
    obj = doc.addObject("Part::Feature", name)
    obj.Shape = shape
lower = Part.makeBox(120, 60, 8)
upper = Part.makeBox(120, 60, 8, FreeCAD.Vector(0, 0, 10))
low = Part.makeCylinder(6, 9, FreeCAD.Vector(60, 30, 0), FreeCAD.Vector(0, 0, 1))
high = Part.makeCylinder(6, 9, FreeCAD.Vector(60, 30, 9), FreeCAD.Vector(0, 0, 1))
feature("Plate_Lower", lower)
feature("Plate_Upper", upper)
feature("Bolt", Part.Compound([low, high]))
doc.recompute()
doc.saveAs(%(path)r)
print("built", %(path)r)
'''
OLD_VOLUME_MM3 = 2 * 120 * 60 * 8 + 2035.75


@unittest.skipUnless(freecad_cmd(), "FreeCAD CLI not available")
@unittest.skipUnless(solver_available(), "ccx not available")
class TestOldFixtureBeamForce(unittest.TestCase):
    """T-257 (review of T-255): a free, honest gate on the OLD fixture. job-beam.json
    carries the force exactly by construction (T-029: 0 % error); that is all this gates.
    The fixture's 120 MPa stress target is historical, undocumented and NOT asserted
    anywhere (see the note in the fixture's expected block).

    The mesh is coarsened to 4 mm / order 1 (the fixture's 2 mm / order 2 meshes about
    100 000 elements); the beam force does not depend on the mesh."""

    @classmethod
    def setUpClass(cls):
        job = json.loads((OLD_FIXTURE / "job-beam.json").read_text())
        job["mesh"] = dict(job["mesh"], size=4.0, order=1)
        try:
            from OptiFEM.core import runner
            runner.memory_guard({"mesh": job["mesh"]}, 1, volume_mm3=OLD_VOLUME_MM3)
        except Exception as exc:                                   # the guard's refusal
            envguard.skip_if_guard_refused(exc)
            raise
        cls.tmp = Path(tempfile.mkdtemp(prefix="t257-old-beam-"))
        build = cls.tmp / "build.py"
        build.write_text(OLD_MODEL % {"path": str(cls.tmp / "model.FCStd")})
        subprocess.run([freecad_cmd(), "-c", "exec(open(%r).read())" % str(build)],
                       cwd=str(cls.tmp), capture_output=True, text=True, timeout=600)
        if not (cls.tmp / "model.FCStd").is_file():
            raise RuntimeError("old fixture model build failed")
        job["workdir"] = "run"
        (cls.tmp / "job.json").write_text(json.dumps(job, indent=1))
        launch = ("import runpy, sys; sys.argv = ['worker.py', %r]; "
                  "runpy.run_path(%r, run_name='__main__')"
                  % (str(cls.tmp / "job.json"), str(ROOT / "Mod" / "OptiFEM" / "worker.py")))
        cls.proc = subprocess.run([freecad_cmd(), "-c", launch],
                                  cwd=str(ROOT / "Mod" / "OptiFEM"), capture_output=True,
                                  text=True, timeout=1800,
                                  env=dict(os.environ, PYTHONPATH=str(ROOT / "Mod")))
        found = sorted((cls.tmp / "run").glob("result.json"))
        cls.payload = json.loads(found[0].read_text()) if found else None

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    def test_beam_bolt_force_within_5_percent_of_20200(self):
        self.assertIsNotNone(self.payload, "the worker left no result.json: %s"
                             % (self.proc.stderr or self.proc.stdout)[-800:])
        force = (self.payload.get("results") or {}).get("bolt_force_N")
        self.assertIsNotNone(force)
        self.assertLessEqual(abs(force - 20200.0) / 20200.0, FORCE_TOLERANCE,
                             "bolt force %.1f N vs 20200 N" % force)


if __name__ == "__main__":
    unittest.main(verbosity=2)
