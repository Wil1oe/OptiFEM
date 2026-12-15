"""T-199: applied geometry must be valid, or the apply must roll back."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import apply_optimum, geometry_check  # noqa: E402


class ShapeStub:
    def __init__(self, valid=True, volume=1.0):
        self.valid = valid
        self.Volume = volume

    def isValid(self):
        return self.valid


class ConstraintStub:
    def __init__(self, name, value):
        self.Name = name
        self.Value = value


class SketchStub:
    def __init__(self, name, valid=True, volume=1.0, solve_status=0,
                 messages=None):
        self.Name = name
        self.Constraints = [ConstraintStub("Datum", 2.0)]
        self.State = ""
        self.Shape = ShapeStub(valid=valid, volume=volume)
        self.solve_status = solve_status
        self.SolverMessages = list(messages or [])

    def getDatum(self, index):
        return self.Constraints[index].Value

    def setDatum(self, index, value):
        self.Constraints[index].Value = getattr(value, "Value", value)

    def solve(self):
        return self.solve_status


class DocStub:
    def __init__(self, objects):
        self.Name = "stub-doc"
        self.Objects = list(objects)
        self.Modified = False
        self.recomputes = 0
        self.on_recompute = []

    def getObject(self, name):
        for obj in self.Objects:
            if getattr(obj, "Name", None) == name:
                return obj
        return None

    def recompute(self):
        self.recomputes += 1
        self.Modified = True
        hooks, self.on_recompute = self.on_recompute, []
        for hook in hooks:
            hook()


def make_study(path, outer="Bamboo_OD", wall="Bamboo_Wall_Thickness"):
    from tests.unit.test_apply_optimum import make_study as full_study
    study = full_study()
    study["parameters"] = [
            {"id": outer, "name": outer, "type": "continuous", "min": 2,
             "max": 60, "unit": "mm",
             "binding": {"kind": "constraint", "sketch": "Sketch.1",
                         "constraint": "Datum"}},
            {"id": wall, "name": wall, "type": "continuous", "min": 1,
             "max": 30, "unit": "mm",
             "binding": {"kind": "constraint", "sketch": "Sketch.3",
                         "constraint": "Datum"}},
    ]
    path.write_text(json.dumps(study, indent=2) + "\n")
    return study


def make_optimization(path, values, digest="a" * 64):
    path = Path(path)
    import hashlib
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"schema": "optifem/optimization/v1", "status": "passed",
            "study": str(path), "chosen": {
                "id": "chosen", "param_hash": "hash", "values": dict(values),
                "status": "passed"}, "study_sha256": sha, "digest": digest,
            "fea": {"mesh": {"size_mm": 8.0, "order": 1}}}


class GeometryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-geo-"))
        self.study_path = self.tmp / "study.json"
        make_study(self.study_path)
        self.optimization = make_optimization(
            self.study_path, {"Bamboo_OD": 42.0,
                              "Bamboo_Wall_Thickness": 4.5})
        self.outer = SketchStub("Sketch.1")
        self.wall = SketchStub("Sketch.3")
        self.doc = DocStub([self.outer, self.wall])

    def apply(self, **kwargs):
        rows = apply_optimum.preview(
            json.loads(self.study_path.read_text()), self.optimization)
        return apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata", backup_directory=self.tmp / "backups",
            doc=self.doc, **kwargs)

    def test_valid_geometry_succeeds(self):
        result = self.apply()
        self.assertTrue(result["geometry"]["valid"])
        self.assertAlmostEqual(self.outer.getDatum(0), 42.0, places=6)
        marker = json.loads(Path(result["marker"]).read_text())
        self.assertTrue(marker["geometry"]["valid"])

    def test_invalid_shape_rolls_back(self):
        # T-216: the shape must become invalid because of the apply (the
        # recompute); an already-invalid shape is now a pre-existing warning.
        def break_shape():
            self.wall.Shape = ShapeStub(valid=False)
        self.doc.on_recompute.append(break_shape)
        before = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        text = str(ctx.exception)
        self.assertIn("applied geometry is invalid", text)
        self.assertIn("Sketch.3", text)
        self.assertIn("shape became invalid", text)
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertAlmostEqual(self.outer.getDatum(0), 2.0, places=6)
        self.assertAlmostEqual(self.wall.getDatum(0), 2.0, places=6)

    def test_conflicting_sketch_rolls_back(self):
        self.outer.SolverMessages = ["conflicting constraints detected"]
        before = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        text = str(ctx.exception)
        self.assertIn("applied geometry is invalid", text)
        self.assertIn("Sketch.1", text)
        self.assertIn("conflicting", text)
        self.assertEqual(self.study_path.read_bytes(), before)

    def test_solve_status_failure_rolls_back(self):
        self.wall.solve_status = 1
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("solve status 1", str(ctx.exception))

    def test_wall_at_half_outer_is_refused_with_values(self):
        self.optimization = make_optimization(
            self.study_path, {"Bamboo_OD": 60.0,
                              "Bamboo_Wall_Thickness": 30.0})
        before = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        text = str(ctx.exception)
        self.assertIn("invalid ring cross-section", text)
        self.assertIn("Bamboo_OD=60 mm", text)
        self.assertIn("Bamboo_Wall_Thickness=30 mm", text)
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertAlmostEqual(self.outer.getDatum(0), 2.0, places=6)

    def test_non_ring_study_has_no_pair(self):
        study = {"parameters": [{"id": "mass", "name": "mass"},
                                {"id": "stress", "name": "stress"}]}
        self.assertEqual(geometry_check.preflight_ring(study, []), [])


class ConsoleCase(GeometryCase):
    def test_console_captured_and_sanitized(self):
        raw = "TopoShapeExpansion.cpp(4847): makeElementFace: resulting face is invalid"
        fake = geometry_check.ConsoleCapture()
        fake.lines = [raw]

        class FakeCapture:
            def __init__(self):
                self.lines = fake.lines

            def __enter__(self):
                return fake

            def __exit__(self, *exc):
                return False

        real = apply_optimum.geometry_check.ConsoleCapture
        apply_optimum.geometry_check.ConsoleCapture = FakeCapture
        try:
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.apply()
        finally:
            apply_optimum.geometry_check.ConsoleCapture = real
        self.assertIn("applied geometry is invalid", str(ctx.exception))
        self.assertIn("makeElementFace", str(ctx.exception))
        self.assertNotIn("TopoShapeExpansion.cpp", str(ctx.exception))

    def test_console_only_warning_is_stored_but_does_not_fail(self):
        fake = geometry_check.ConsoleCapture()
        fake.lines = ["CalculiX: warning: unused card"]

        class FakeCapture:
            def __init__(self):
                self.lines = fake.lines

            def __enter__(self):
                return fake

            def __exit__(self, *exc):
                return False

        real = apply_optimum.geometry_check.ConsoleCapture
        apply_optimum.geometry_check.ConsoleCapture = FakeCapture
        try:
            result = self.apply()
        finally:
            apply_optimum.geometry_check.ConsoleCapture = real
        self.assertTrue(result["geometry"]["valid"])
        marker = json.loads(Path(result["marker"]).read_text())
        self.assertIn("CalculiX: warning: unused card",
                      marker["geometry"]["console"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
