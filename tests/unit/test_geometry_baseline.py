"""T-216: the Apply optimum geometry check is baseline-relative (G-070).

Sketches are wire-only (Volume 0) and some healthy models carry shapes that
were never valid; only regressions caused by the apply may block it.
"""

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
from tests.unit.test_apply_geometry import (  # noqa: E402
    ConstraintStub, make_optimization, make_study)


class Shape:
    def __init__(self, valid=True, volume=0.0, solids=0):
        self.valid = valid
        self.Volume = volume
        self.Solids = [object()] * solids

    def isValid(self):
        return self.valid


def wires():
    return Shape(valid=True, volume=0.0, solids=0)


def solid(volume=1000.0, valid=True):
    return Shape(valid=valid, volume=volume, solids=1)


class Obj:
    def __init__(self, name, shape=None, state=None, deps=None):
        self.Name = name
        self.TypeId = "Part::Feature"
        self.State = list(state or [])
        if shape is not None:
            self.Shape = shape
        self.InListRecursive = list(deps or [])


class Sketch(Obj):
    def __init__(self, name, deps=None, messages=None):
        super().__init__(name, shape=wires(), deps=deps)
        self.TypeId = "Sketcher::SketchObject"
        self.Constraints = [ConstraintStub("Datum", 2.0)]
        self.SolverMessages = list(messages or [])

    def getDatum(self, index):
        return self.Constraints[index].Value

    def setDatum(self, index, value):
        self.Constraints[index].Value = getattr(value, "Value", value)

    def solve(self):
        return 0


class Doc:
    def __init__(self, objects):
        self.Name = "fake-doc"
        self.Objects = list(objects)
        self.Modified = False
        self.on_recompute = []

    def getObject(self, name):
        for obj in self.Objects:
            if obj.Name == name:
                return obj
        return None

    def recompute(self):
        self.Modified = True
        hooks, self.on_recompute = self.on_recompute, []
        for hook in hooks:
            hook()


def model():
    """Mirror of test-1.FCStd: sketch -> Pad -> Body, plus an invalid Pad001."""
    pad = Obj("Pad", solid(125663.7))
    body = Obj("Body", solid(125663.7))
    pad001 = Obj("Pad001", solid(141371.7, valid=False))
    body001 = Obj("Body001", solid(141371.7, valid=False))
    binder = Obj("CopyPad", Shape(valid=True, volume=0.0, solids=0))
    label = Obj("Label")  # no Shape: never part of the baseline
    sketch = Sketch("Sketch.1", deps=[pad, body, binder, pad001, body001,
                                      label])
    other = Sketch("Sketch.3", deps=[pad, body])
    doc = Doc([sketch, other, pad, body, pad001, body001, binder, label])
    return doc


RECORDS = [{"object": "Sketch.1"}, {"object": "Sketch.3"}]


class ValidateCase(unittest.TestCase):
    def setUp(self):
        self.doc = model()
        self.baseline = geometry_check.snapshot(
            self.doc, ["Sketch.1", "Sketch.3"])

    def check(self):
        return geometry_check.validate_document(
            self.doc, RECORDS, [], baseline=self.baseline)

    def test_snapshot_covers_dependents_with_shape(self):
        self.assertEqual(
            sorted(self.baseline),
            sorted(["Sketch.1", "Sketch.3", "Pad", "Body", "Pad001",
                    "Body001", "CopyPad"]))
        self.assertEqual(self.baseline["Pad"]["solids"], 1)
        self.assertEqual(self.baseline["Sketch.1"]["solids"], 0)
        self.assertFalse(self.baseline["Pad001"]["shape_valid"])

    def test_wire_only_sketch_with_zero_volume_does_not_block(self):
        result = self.check()
        self.assertTrue(result["valid"], result["reason"])
        self.assertIn("Sketch.1", result["checked"])
        self.assertIn("Pad", result["checked"])
        self.assertEqual(result["baseline"], self.baseline)

    def test_solid_losing_all_volume_blocks(self):
        self.doc.getObject("Pad").Shape = Shape(volume=0.0, solids=0)
        result = self.check()
        self.assertFalse(result["valid"])
        self.assertIn("Pad lost all solids", result["reason"])

    def test_solid_with_non_positive_volume_blocks(self):
        self.doc.getObject("Body").Shape = solid(volume=-1.0)
        result = self.check()
        self.assertFalse(result["valid"])
        self.assertIn("Body solid volume is not positive", result["reason"])

    def test_valid_to_invalid_shape_blocks(self):
        self.doc.getObject("Pad").Shape = solid(valid=False)
        result = self.check()
        self.assertFalse(result["valid"])
        self.assertIn("Pad shape became invalid", result["reason"])

    def test_pre_existing_invalid_shape_is_only_a_warning(self):
        result = self.check()
        self.assertTrue(result["valid"])
        flagged = {entry["object"]: entry for entry in result["warnings"]
                   if entry.get("pre_existing")}
        self.assertEqual(sorted(flagged), ["Body001", "Pad001"])
        for entry in flagged.values():
            self.assertTrue(entry["message"].startswith("pre-existing:"))

    def test_pre_existing_error_state_is_only_a_warning(self):
        self.doc.getObject("Pad001").State = ["Invalid"]
        self.baseline = geometry_check.snapshot(self.doc, ["Sketch.1"])
        result = self.check()
        self.assertTrue(result["valid"], result["reason"])
        messages = [entry["message"] for entry in result["warnings"]
                    if entry["object"] == "Pad001"]
        self.assertTrue(any("pre-existing" in m and "error state" in m
                            for m in messages), messages)

    def test_newly_errored_recompute_state_blocks(self):
        self.doc.getObject("Pad").State = ["Invalid", "Touched"]
        result = self.check()
        self.assertFalse(result["valid"])
        self.assertIn("Pad is newly in an error/invalid recompute state",
                      result["reason"])

    def test_document_object_isvalid_false_counts_as_error_state(self):
        pad = self.doc.getObject("Pad")
        pad.isValid = lambda: False
        result = self.check()
        self.assertFalse(result["valid"])
        self.assertIn("Pad is newly in an error", result["reason"])

    def test_conflicting_sketch_still_blocks(self):
        self.doc.getObject("Sketch.3").SolverMessages = [
            "conflicting constraints: 3, 4"]
        result = self.check()
        self.assertFalse(result["valid"])
        self.assertIn("Sketch.3 conflicting constraints", result["reason"])

    def test_make_element_face_console_rule_still_blocks(self):
        result = geometry_check.validate_document(
            self.doc, RECORDS,
            ["TopoShapeExpansion.cpp(4847): makeElementFace: resulting "
             "face is invalid"], baseline=self.baseline)
        self.assertFalse(result["valid"])
        self.assertIn("makeElementFace", result["reason"])

    def test_no_baseline_skips_volume_for_solid_less_shapes(self):
        result = geometry_check.validate_document(self.doc, RECORDS, [])
        self.assertTrue(result["valid"], result["reason"])
        self.assertIsNone(result["baseline"])
        for key in ("valid", "reason", "warnings", "checked", "console"):
            self.assertIn(key, result)

    def test_no_baseline_still_checks_volume_of_solids(self):
        records = [{"object": "Pad"}]
        self.doc.getObject("Pad").Shape = solid(volume=0.0)
        result = geometry_check.validate_document(self.doc, records, [])
        self.assertFalse(result["valid"])
        self.assertIn("Pad shape volume is not positive", result["reason"])

    def test_no_baseline_still_blocks_invalid_shape(self):
        self.doc.getObject("Sketch.1").Shape = Shape(valid=False)
        result = geometry_check.validate_document(self.doc, RECORDS, [])
        self.assertFalse(result["valid"])
        self.assertIn("Sketch.1 shape is invalid", result["reason"])


class ApplyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-baseline-"))
        self.study_path = self.tmp / "study.json"
        make_study(self.study_path)
        self.optimization = make_optimization(
            self.study_path, {"Bamboo_OD": 42.0,
                              "Bamboo_Wall_Thickness": 4.5})
        self.doc = model()

    def apply(self):
        rows = apply_optimum.preview(
            json.loads(self.study_path.read_text()), self.optimization)
        return apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata", backup_directory=self.tmp / "b",
            doc=self.doc)

    def test_sketch_bound_model_applies(self):
        result = self.apply()
        self.assertTrue(result["geometry"]["valid"], result["geometry"])
        self.assertAlmostEqual(
            self.doc.getObject("Sketch.1").getDatum(0), 42.0, places=6)
        marker = json.loads(Path(result["marker"]).read_text())
        self.assertIn("Pad", marker["geometry"]["baseline"])
        self.assertTrue(any(entry.get("pre_existing")
                            for entry in marker["geometry"]["warnings"]))

    def test_apply_that_breaks_the_pad_is_refused_and_rolled_back(self):
        def break_pad():
            self.doc.getObject("Pad").Shape = Shape(volume=0.0, solids=0)
        self.doc.on_recompute.append(break_pad)
        before = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        text = str(ctx.exception)
        self.assertIn("applied geometry is invalid", text)
        self.assertIn("Pad lost all solids", text)
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertAlmostEqual(
            self.doc.getObject("Sketch.1").getDatum(0), 2.0, places=6)
        self.assertAlmostEqual(
            self.doc.getObject("Sketch.3").getDatum(0), 2.0, places=6)
        self.assertFalse(apply_optimum.marker_path(self.study_path).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
