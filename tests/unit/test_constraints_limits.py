"""T-154: optimization limits and the material-yield option."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.gui import constraints_panel as logic


MATERIALS = ("# optifem-units: stress=MPa density=kg/m3\n"
             "name,E,nu,density,yield\n"
             "Alloy250,210000,0.3,7850,250\n"
             "Alloy120,70000,0.33,2700,120\n")
# A row without yield is rejected by the reader itself (P012-style message).
NO_YIELD_CSV = ("# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\n"
                "Alloy250,210000,0.3,7850,250\n"
                "NoYield,110000,0.34,4400,\n")


def study(parts=None):
    return {
        "name": "limits-study",
        "base_document": "model.FCStd",
        "particles": [],
        "parameters": [{"id": "Length", "type": "continuous", "min": 10.0,
                        "max": 20.0, "active": True}],
        "parts": parts or [{"name": "A", "material": "Alloy250"},
                           {"name": "B", "material": "Alloy120"}],
        "materials_file": "materials.csv",
        "optimization": {"limits": {"max_displacement_mm": 5.0,
                                    "max_stress_mpa": 30.0}},
    }


def write_study(tmp, payload):
    base = Path(tmp)
    path = base / "study.json"
    path.write_text(json.dumps(payload, indent=2))
    (base / "materials.csv").write_text(MATERIALS)
    return path


class TestLimitsRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t154-limits-"))
        self.path = write_study(self.tmp, study())

    def test_read_limits(self):
        self.assertEqual(logic.read_limits(study()), (5.0, 30.0))
        self.assertEqual(logic.read_limits({}), (None, None))

    def test_apply_limits_does_not_mutate(self):
        payload = study()
        updated = logic.apply_limits(payload, 2.5, 180.0)
        self.assertEqual(updated["optimization"]["limits"],
                         {"max_displacement_mm": 2.5, "max_stress_mpa": 180.0})
        self.assertEqual(payload["optimization"]["limits"]["max_displacement_mm"], 5.0)

    def test_write_limits_round_trip(self):
        logic.write_limits(self.path, 3.25, 145.0)
        payload = json.loads(self.path.read_text())
        self.assertEqual(logic.read_limits(payload), (3.25, 145.0))

    def test_validation_rejects_nonpositive(self):
        self.assertIn("displacement", logic.validate_limits(0.0, 30.0))
        self.assertIn("stress", logic.validate_limits(5.0, -1.0))
        self.assertIn("stress", logic.validate_limits(5.0, float("nan")))
        self.assertEqual(logic.validate_limits(5.0, 30.0), "")
        with self.assertRaises(ValueError):
            logic.apply_limits(study(), 5.0, 0.0)


class TestMaterialSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t155-mat-"))
        self.path = write_study(self.tmp, study())

    def test_used_materials_lists_only_referenced_names(self):
        payload = study(parts=[{"name": "A", "material": "Alloy250"},
                               {"name": "B", "material": "Alloy250"},
                               {"name": "C", "material": "Alloy120"}])
        self.assertEqual(logic.used_materials(payload), ["Alloy250", "Alloy120"])

    def test_used_materials_empty_without_parts(self):
        self.assertEqual(logic.used_materials({}), [])

    def test_explicit_material_uses_its_own_yield(self):
        result = logic.yield_limit(study(), self.tmp, 2.0, "Alloy250")
        self.assertTrue(result["ok"], result)
        self.assertAlmostEqual(result["value"], 125.0)   # 250 / 2
        self.assertEqual(result["governing"], "Alloy250")

    def test_used_material_missing_from_csv_is_refused(self):
        payload = study(parts=[{"name": "A", "material": "Alloy250"},
                               {"name": "B", "material": "GhostAlloy"}])
        result = logic.yield_limit(payload, self.tmp, 1.0, "GhostAlloy")
        self.assertFalse(result["ok"])
        # The CSV reader refuses the whole file first (P012), naming the part.
        self.assertIn("P012", result["reason"])
        self.assertIn("GhostAlloy", result["reason"])
        self.assertIsNone(result["value"])

    def test_governing_refuses_when_any_used_material_lacks_yield(self):
        payload = study(parts=[{"name": "A", "material": "Alloy250"},
                               {"name": "B", "material": "GhostAlloy"}])
        result = logic.yield_limit(payload, self.tmp, 1.0)
        self.assertFalse(result["ok"])
        self.assertIn("P012", result["reason"])
        self.assertIn("GhostAlloy", result["reason"])

    def test_unknown_material_is_refused(self):
        result = logic.yield_limit(study(), self.tmp, 1.0, "Ghost")
        self.assertFalse(result["ok"])
        self.assertIn("not used", result["reason"])

    def test_stress_source_round_trip(self):
        payload = logic.apply_limits(study(), 4.0, 60.0,
                                     {"mode": "yield", "material": "Alloy120", "fos": 2.0})
        limits = payload["optimization"]["limits"]
        self.assertEqual(limits["stress_source"],
                         {"mode": "yield", "material": "Alloy120", "fos": 2.0})
        self.assertEqual(logic.stress_source(payload)["material"], "Alloy120")
        manual = logic.apply_limits(payload, 4.0, 60.0)
        self.assertNotIn("stress_source", manual["optimization"]["limits"])


class TestYieldOption(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t154-yield-"))
        self.path = write_study(self.tmp, study())

    def test_min_yield_over_fos_and_governing_material(self):
        result = logic.yield_limit(study(), self.tmp, 2.0)
        self.assertTrue(result["ok"], result)
        self.assertAlmostEqual(result["value"], 60.0)   # 120 / 2
        self.assertEqual(result["governing"], "Alloy120")
        self.assertIn("Alloy120", result["reason"])

    def test_default_fos_is_one(self):
        result = logic.yield_limit(study(), self.tmp, 1.0)
        self.assertAlmostEqual(result["value"], 120.0)

    def test_missing_yield_row_is_refused(self):
        (self.tmp / "materials.csv").write_text(NO_YIELD_CSV)
        result = logic.yield_limit(study(), self.tmp, 1.5)
        self.assertFalse(result["ok"])
        self.assertIn("yield", result["reason"])

    def test_unknown_material_names_the_part_material(self):
        payload = study(parts=[{"name": "A", "material": "Alloy250"},
                               {"name": "C", "material": "GhostAlloy"}])
        result = logic.yield_limit(payload, self.tmp, 1.5)
        self.assertFalse(result["ok"])
        self.assertIn("GhostAlloy", result["reason"])

    def test_missing_materials_file_refuses(self):
        empty = Path(tempfile.mkdtemp(prefix="t154-empty-"))
        result = logic.yield_limit(study(), empty, 1.0)
        self.assertFalse(result["ok"])
        self.assertTrue(result["reason"])

    def test_bad_fos_refuses(self):
        self.assertFalse(logic.yield_limit(study(), self.tmp, 0)["ok"])
        self.assertFalse(logic.yield_limit(study(), self.tmp, "x")["ok"])


if __name__ == "__main__":
    unittest.main()
