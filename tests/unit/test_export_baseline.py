"""T-144: export baseline must be a distinct reference, never the optimum."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import study_db

_spec = importlib.util.spec_from_file_location("run_study_t144", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


def row(values, status="done"):
    return {"status": status, "parameters": json.dumps(values)}


class TestBaselineSelection(unittest.TestCase):
    def setUp(self):
        self.a = {"Tube_OD": 14.0, "Tube_Wall": 9.9}
        self.b = {"Tube_OD": 14.5, "Tube_Wall": 9.8}
        self.c = {"Tube_OD": 13.2, "Tube_Wall": 10.0}

    def test_fast_path_row_zero_falls_back_to_row_one(self):
        rows = [row(self.a), row(self.b)]
        optimum = study_db.canonical_hash(self.a)
        selection = run_study._select_baseline(rows, optimum)
        self.assertEqual(selection["source"], "DOE row 1")
        self.assertNotEqual(selection["hash"], optimum)
        self.assertEqual(selection["values"], self.b)

    def test_single_row_has_no_baseline_and_a_reason(self):
        rows = [row(self.a)]
        optimum = study_db.canonical_hash(self.a)
        selection = run_study._select_baseline(rows, optimum)
        self.assertIsNone(selection["source"])
        self.assertIn("no distinct reference run", selection["reason"])
        self.assertNotIn("hash", selection)

    def test_nominal_design_wins_over_other_rows(self):
        rows = [row(self.a), row(self.b), row(self.c)]
        optimum = study_db.canonical_hash(self.a)
        selection = run_study._select_baseline(rows, optimum, nominal=self.c)
        self.assertEqual(selection["source"], "nominal model")
        self.assertEqual(selection["values"], self.c)
        self.assertNotEqual(selection["hash"], optimum)

    def test_failed_rows_are_never_baseline(self):
        rows = [row(self.a), row(self.b, status="failed"), row(self.c)]
        optimum = study_db.canonical_hash(self.a)
        selection = run_study._select_baseline(rows, optimum)
        self.assertEqual(selection["source"], "DOE row 2")
        self.assertEqual(selection["values"], self.c)

    def test_nominal_that_equals_the_optimum_is_skipped(self):
        rows = [row(self.a), row(self.b)]
        optimum = study_db.canonical_hash(self.a)
        selection = run_study._select_baseline(rows, optimum, nominal=self.a)
        self.assertEqual(selection["source"], "DOE row 1")
        self.assertNotEqual(selection["hash"], optimum)

    def test_nominal_values_from_fixed_parameters(self):
        study = {"parameters": [{"id": "Tube_OD", "fixed": True, "value": 14.0},
                                {"id": "Tube_Wall", "fixed": True, "value": 9.9}]}
        self.assertEqual(run_study._nominal_values(study),
                         {"Tube_OD": 14.0, "Tube_Wall": 9.9})
        self.assertIsNone(run_study._nominal_values({}))


if __name__ == "__main__":
    unittest.main()
