"""T-099: a cylindrical boss solves with a fixed curved face and axial force.

Self-contained: generates a Part::Cylinder, discovers which face is the lateral
cylinder and which is the planar top, writes the study, then runs one variant.
"""

import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import envguard

ROOT = Path(__file__).resolve().parents[2]
# G-064 / G-067 (T-214): force = magnitude x unit(direction). A positive
# magnitude with a -Z direction is the axial push the test means; the old
# T-148 fixture (-1000 x [0,0,-1]) now pulls in +Z.
LOAD_MAGNITUDE = 1000.0
LOAD_DIRECTION = [0, 0, -1]

GENERATE = '''
import json, sys
from pathlib import Path

def build():
    import FreeCAD as App
    import Part
    doc = App.newDocument("study_cylinder")
    cyl = doc.addObject("Part::Cylinder", "Boss")
    cyl.Radius = 10.0
    cyl.Height = 30.0
    doc.recompute()
    base = Path(sys.argv[0]).resolve().parent if "__file__" in globals() else Path.cwd()
    path = base / "model.FCStd"
    doc.saveAs(str(path))
    shape = cyl.Shape
    faces = {}
    for index in range(1, len(shape.Faces) + 1):
        face = shape.getElement("Face%d" % index)
        surface = getattr(face, "Surface", None)
        kind = str(getattr(surface, "TypeId", "") or type(surface).__name__)
        center = face.CenterOfMass
        faces["Face%d" % index] = {"surface": kind, "z": center.z,
                                   "radius": float(getattr(surface, "Radius", 0.0) or 0.0)}
    (base / "faces.json").write_text(json.dumps(faces, indent=2))
    App.closeDocument(doc.Name)
    print("built", path)

build()
'''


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
class TestCylindricalBoss(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="t099-cyl-"))
        (cls.tmp / "build.py").write_text(GENERATE)
        subprocess.run([freecad_cmd(), "-c",
                        "exec(open(%r).read())" % str(cls.tmp / "build.py")],
                       cwd=str(cls.tmp), capture_output=True, text=True, timeout=600)
        faces = json.loads((cls.tmp / "faces.json").read_text())
        cylinder = next((name for name, info in faces.items()
                         if "Cylinder" in info["surface"]), None)
        top = max((name for name, info in faces.items()
                   if "Plane" in info["surface"]), key=lambda name: faces[name]["z"])
        cls.cylinder_face, cls.top_face = cylinder, top
        study = {
            "schema": "optifem/study/v1", "name": "study_cylinder",
            "base_document": "model.FCStd",
            "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
            "parameters": [{"id": "Radius", "label": "Boss radius", "type": "continuous",
                            "min": 10.0, "max": 10.4, "unit": "mm", "active": True,
                            "binding": {"kind": "property", "object": "Boss",
                                        "property": "Radius"}}],
            "couplings": [],
            "parts": [{"name": "Boss", "role": "structure", "material": "Steel",
                       "mesh": {"size": 4, "order": 1}}],
            "materials_file": "materials.csv",
            "loads": [
                {"id": "FIX1", "name": "wall", "type": "fixed",
                 "target": {"kind": "face", "part": "Boss", "sub": cylinder},
                 "dof": ["ux", "uy", "uz"], "value": 0.0},
                # G-064 (see core/deck.py _load_components): force =
                # magnitude x unit(direction); the direction carries the sign.
                {"id": "LC1", "name": "axial", "type": "force",
                 "target": {"kind": "face", "part": "Boss", "sub": top},
                 "magnitude": LOAD_MAGNITUDE, "direction": LOAD_DIRECTION,
                 "dof": 3, "total": True},
            ],
            "bolts": [], "contacts": {"pairs": [], "overrides": []},
            "constraints": [], "objective": {}, "solver": {"timeout_s": 600},
            "optimization": {}, "output": {},
            "material": {"name": "Steel", "E": 210000, "nu": 0.3, "density": 7.85e-9},
            "mesh": {"size": 4, "order": 1},
            "reaction_node_set": "",
        }
        (cls.tmp / "study.json").write_text(json.dumps(study, indent=2))
        (cls.tmp / "materials.csv").write_text(
            "# optifem-units: stress=MPa density=kg/m3\n"
            "name,E,nu,density,yield\nSteel,210000,0.3,7850,250\n")
        workdir = cls.tmp / "run"
        cls.proc = subprocess.run(
            ["bash", str(ROOT / "runner" / "optifem-run"), str(ROOT / "run_study.py"),
             "--study", str(cls.tmp / "study.json"), "--samples", "1", "--workers", "1",
             "--workdir", str(workdir)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=1800)
        if envguard.guard_refusal(cls.proc.stderr) or envguard.guard_refusal(cls.proc.stdout):
            shutil.rmtree(cls.tmp, ignore_errors=True)  # G-137: a SKIP, not an error
            envguard.skip_if_guard_refused(cls.proc.stderr, cls.proc.stdout)
        cls.summary = json.loads((workdir / "summary.json").read_text())
        results = sorted(workdir.glob("variants/*/run/result.json"))
        cls.result = json.loads(results[0].read_text()) if results else None
        inps = sorted(workdir.glob("variants/*/run/job.inp"))
        cls.inp = inps[0].read_text() if inps else ""

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_curved_face_resolved(self):
        resolution = {item["load"]: item for item in self.result["target_resolution"]}
        surfaces = {item["detail"].get("surface") for item in resolution.values()
                    if isinstance(item.get("detail"), dict)}
        self.assertIn("Cylinder", surfaces, resolution)
        counts = [item["count"] for item in resolution.values()]

    def test_variant_solves(self):
        self.assertEqual(self.summary["completed"], 1, msg=self.proc.stderr[-1500:])
        self.assertEqual(self.summary["failed"], 0)
        self.assertEqual(self.result["status"], "ok")
        self.assertGreater(self.result["results"]["max_displacement_mm"], 0.0)

    def test_boundary_covers_cylinder_nodes(self):
        boundary = self.inp.split("*BOUNDARY", 1)[1].split("*CLOAD", 1)[0]
        rows = [row for row in boundary.splitlines() if row.strip()]
        cylinder = next(item for item in self.result["target_resolution"]
                        if item["detail"].get("surface") == "Cylinder")
        self.assertEqual(len(rows), cylinder["count"] * 3)

    def test_cload_has_one_row_per_face_node(self):
        cload = self.inp.split("*CLOAD", 1)[1].split("*", 1)[0]
        rows = [row for row in cload.splitlines() if row.strip()]
        ids = [row.split(",")[0].strip() for row in rows]
        self.assertEqual(len(ids), len(set(ids)), "duplicate node in *CLOAD")
        force = next(item for item in self.result["target_resolution"]
                     if item["load"] != 1)
        self.assertEqual(len(rows), force["count"])
        # G-064: expected sign derived from the direction (magnitude > 0), so
        # [0, 0, -1] pushes in -Z on DOF 3; no other DOF is loaded.
        expected = math.copysign(1.0, LOAD_MAGNITUDE * LOAD_DIRECTION[2])
        for row in rows:
            parts = [item.strip() for item in row.split(",")]
            self.assertEqual(int(parts[1]), 3, row)
            self.assertEqual(math.copysign(1.0, float(parts[2])), expected, row)
            self.assertNotEqual(float(parts[2]), 0.0, row)


if __name__ == "__main__":
    unittest.main(verbosity=2)
