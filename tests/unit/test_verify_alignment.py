"""T-147: verify must run the selected DOE row (fixed params, no index drift)."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import parameters, study_db

_spec = importlib.util.spec_from_file_location("run_study_t147", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


STUDY = {
    "parameters": [
        {"id": "Length", "type": "continuous", "min": 100.0, "max": 200.0,
         "fixed": True, "value": 150.0,
         "binding": {"kind": "property", "object": "Pad001", "property": "Length"}},
        {"id": "Pad001.Length", "type": "continuous", "min": 10.0, "max": 40.0,
         "fixed": True, "value": 25.0,
         "binding": {"kind": "property", "object": "Pad001", "property": "Length"}},
        {"id": "Width", "type": "continuous", "min": 10.0, "max": 30.0,
         "active": True,
         "binding": {"kind": "property", "object": "Pad002", "property": "Length"}},
    ]
}


def record(values, ok=True, mass=0.05, stress=10.0, disp=0.1):
    return {"ok": ok, "values": values, "peak_rss": 1,
            "param_hash": study_db.canonical_hash(values),
            "result": {"results": {"mass_kg": mass, "max_stress_mpa": stress,
                                   "max_displacement_mm": disp}}}


class TestVerifyAlignment(unittest.TestCase):
    def setUp(self):
        self.space = parameters.build_space(STUDY)
        run_study.DISP_LIMIT_MM = 5.0
        run_study.STRESS_LIMIT_MPA = 30.0

    def test_fixed_parameters_are_added_to_values(self):
        merged = run_study._with_fixed({"Width": 20.0}, self.space)
        self.assertEqual(merged["Length"], 150.0)
        self.assertEqual(merged["Pad001.Length"], 25.0)
        self.assertEqual(merged["Width"], 20.0)

    def test_existing_values_are_not_overwritten(self):
        merged = run_study._with_fixed(
            {"Width": 20.0, "Length": 175.0}, self.space)
        self.assertEqual(merged["Length"], 175.0)

    def test_fixed_without_a_value_is_not_invented(self):
        study = {"parameters": [{"id": "Held", "type": "continuous", "min": 1.0,
                                 "max": 2.0, "fixed": True}]}
        space = parameters.build_space(study)
        self.assertNotIn("Held", run_study._with_fixed({}, space))

    def test_targets_carry_values_for_the_successful_records_only(self):
        first = {"Width": 12.0, "Length": 150.0, "Pad001.Length": 25.0}
        second = {"Width": 22.0, "Length": 150.0, "Pad001.Length": 25.0}
        records = [record(first, ok=False), record(first), record(second)]
        X, mass, stress, disp, values = run_study._targets(records, STUDY, self.space)
        self.assertEqual(len(X), 2)
        self.assertEqual(values[0], first)
        self.assertEqual(values[1], second)
        # index 0 must be the first *successful* row, not the failed one
        self.assertEqual(values[0]["Width"], 12.0)

    def test_selection_mismatch_is_empty_when_hashes_match(self):
        values = {"Width": 20.0, "Length": 150.0, "Pad001.Length": 25.0}
        chosen = {study_db.canonical_hash(values)}
        self.assertEqual(run_study._selection_mismatch([record(values)], chosen), [])

    def test_selection_mismatch_reports_the_drifted_hash(self):
        chosen_values = {"Width": 20.0, "Length": 150.0, "Pad001.Length": 25.0}
        drifted = {"Width": 20.0}   # fixed parameters dropped
        chosen = {study_db.canonical_hash(chosen_values)}
        mismatched = run_study._selection_mismatch([record(drifted)], chosen)
        self.assertEqual(mismatched, [study_db.canonical_hash(drifted)])


if __name__ == "__main__":
    unittest.main()
