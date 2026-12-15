#!/usr/bin/env python3
"""SPEC 5.4 material CSV import: parse, units, and row/column errors."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import materials  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "materials"


class TestIsotropic(unittest.TestCase):
    def test_full_isotropic_row(self):
        rows = materials.import_csv(FIXTURES / "isotropic.csv")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["name"], "5083-H116")
        self.assertEqual(row["model"], "isotropic")
        self.assertAlmostEqual(row["E"], 71000.0)
        self.assertAlmostEqual(row["nu"], 0.33)
        self.assertAlmostEqual(row["density"], 2660.0)
        self.assertAlmostEqual(row["yield"], 228.0)
        self.assertAlmostEqual(row["friction"], 0.25)
        self.assertAlmostEqual(row["thermal_expansion"], 24.0)
        self.assertEqual(row["notes"], "marine grade")
        self.assertEqual(row["units"], {"stress": "MPa", "density": "kg/m3"})

    def test_density_is_kg_per_m3_not_converted(self):
        row = materials.import_csv(FIXTURES / "isotropic.csv")[0]
        self.assertEqual(row["density"], 2660.0)


class TestOrthotropic(unittest.TestCase):
    def test_full_orthotropic_row(self):
        rows = materials.import_csv(FIXTURES / "orthotropic.csv", axis="cylindrical")
        row = rows[0]
        self.assertEqual(row["model"], "orthotropic")
        self.assertEqual(row["axis"], "cylindrical")
        for column in materials.ORTHOTROPIC_COLUMNS:
            self.assertIn(column, row)
        self.assertAlmostEqual(row["E1"], 12000.0)
        self.assertAlmostEqual(row["G23"], 1000.0)

    def test_axis_is_data_and_validated(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_csv(FIXTURES / "orthotropic.csv", axis="spherical")
        self.assertEqual(caught.exception.column, "axis")


class TestOptionalAndFriction(unittest.TestCase):
    def test_friction_default(self):
        rows = materials.import_csv(FIXTURES / "isotropic.csv")
        self.assertAlmostEqual(materials.friction_default(rows, "5083-H116"), 0.25)

    def test_missing_friction_uses_fallback(self):
        text = ("# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\nSteel,210000,0.3,7850,355\n")
        rows = materials.import_text(text)
        self.assertIsNone(materials.friction_default(rows, "Steel"))
        self.assertEqual(materials.friction_default(rows, "Steel", fallback=0.2), 0.2)


class TestUnits(unittest.TestCase):
    def test_missing_declaration_is_rejected(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_text("name,E,nu,density,yield\nSteel,1,0.3,1,1\n")
        self.assertEqual(caught.exception.row, 1)
        self.assertEqual(caught.exception.column, "units")

    def test_unsupported_unit_is_rejected(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_csv(FIXTURES / "bad_units.csv")
        self.assertEqual(caught.exception.column, "units")
        self.assertIn("GPa", str(caught.exception))

    def test_unknown_unit_key_is_rejected(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.parse_units("stress=MPa density=kg/m3 length=mm")
        self.assertIn("length", str(caught.exception))

    def test_duplicate_unit_key_is_rejected(self):
        with self.assertRaises(materials.MaterialError):
            materials.parse_units("stress=MPa stress=MPa density=kg/m3")


class TestErrors(unittest.TestCase):
    def test_duplicate_material_names(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_csv(FIXTURES / "duplicate.csv")
        self.assertEqual(caught.exception.row, 3)
        self.assertEqual(caught.exception.column, "name")

    def test_incomplete_material_sets(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_csv(FIXTURES / "incomplete.csv")
        self.assertEqual(caught.exception.row, 2)
        self.assertIn("neither", str(caught.exception))

    def test_unknown_column(self):
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_csv(FIXTURES / "unknown_column.csv")
        self.assertEqual(caught.exception.row, 1)
        self.assertEqual(caught.exception.column, "colour")

    def test_missing_density_column(self):
        text = ("# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,yield\nSteel,210000,0.3,355\n")
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_text(text)
        self.assertEqual(caught.exception.column, "density")

    def test_missing_name_value(self):
        text = ("# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\n,210000,0.3,7850,355\n")
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_text(text)
        self.assertEqual(caught.exception.column, "name")

    def test_non_numeric_value(self):
        text = ("# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\nSteel,high,0.3,7850,355\n")
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_text(text)
        self.assertEqual(caught.exception.column, "E")
        self.assertIn("row 2", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
