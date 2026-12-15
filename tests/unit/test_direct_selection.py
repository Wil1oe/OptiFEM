"""T-149: selection=direct picks the lightest measured feasible DOE row."""

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

_spec = importlib.util.spec_from_file_location("run_study_t149", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


def record(values, mass, stress, disp, source="cad", ok=True):
    return {"ok": ok, "values": values, "peak_rss": 1,
            "result": {"results": {"mass_kg": mass, "mass_source": source,
                                   "max_stress_mpa": stress,
                                   "max_displacement_mm": disp}}}


class TestSelectionMode(unittest.TestCase):
    def setUp(self):
        run_study.STRESS_LIMIT_MPA = 30.0
        run_study.DISP_LIMIT_MM = 5.0
        self.study = {"optimization": {"selection": "direct"}}

    def test_default_is_surrogate(self):
        self.assertEqual(run_study._resolve_selection({}), "surrogate")

    def test_direct_is_accepted(self):
        self.assertEqual(run_study._resolve_selection(self.study), "direct")

    def test_invalid_falls_back_with_a_warning(self):
        stream = io.StringIO()
        with redirect_stderr(stream):
            mode = run_study._resolve_selection({"optimization": {"selection": "nope"}})
        self.assertEqual(mode, "surrogate")
        self.assertIn("WARNING", stream.getvalue())
        self.assertIn("nope", stream.getvalue())


class TestDirectChoice(unittest.TestCase):
    def setUp(self):
        run_study.STRESS_LIMIT_MPA = 30.0
        run_study.DISP_LIMIT_MM = 5.0
        self.study = {}

    def test_picks_the_lightest_feasible_row(self):
        rows = run_study._direct_candidates([
            record({"A": 1.0}, 0.05, 10.0, 0.1),
            record({"A": 2.0}, 0.03, 25.0, 1.0),
            record({"A": 3.0}, 0.02, 45.0, 0.2),   # infeasible stress
            record({"A": 4.0}, 0.04, 12.0, 9.0),   # infeasible displacement
        ], self.study)
        self.assertEqual([row["feasible"] for row in rows],
                         [True, True, False, False])
        chosen, closest = run_study._direct_choice(rows)
        self.assertEqual(closest, [])
        self.assertEqual(chosen["values"], {"A": 2.0})
        self.assertAlmostEqual(chosen["mass_kg"], 0.03)
        self.assertEqual(chosen["mass_source"], "cad")

    def test_no_feasible_row_lists_closest_margins(self):
        rows = run_study._direct_candidates([
            record({"A": 1.0}, 0.05, 40.0, 9.0),
            record({"A": 2.0}, 0.04, 45.0, 0.2),
            record({"A": 3.0}, 0.06, 31.0, 0.1),
            record({"A": 4.0}, 0.07, 90.0, 20.0),
        ], self.study)
        chosen, closest = run_study._direct_choice(rows)
        self.assertIsNone(chosen)
        self.assertEqual(len(closest), 3)
        self.assertEqual(closest[0]["values"], {"A": 3.0})  # 31/30 is the closest miss

    def test_failed_records_are_skipped_and_mass_falls_back(self):
        rows = run_study._direct_candidates([
            record({"A": 1.0}, 0.05, 10.0, 0.1, ok=False),
            {"ok": True, "values": {"A": 9.0}, "peak_rss": 1,
             "result": {"results": {"max_stress_mpa": 5.0, "max_displacement_mm": 0.1}}},
        ], {"material": {"density": 2700.0}, "parts": [{"name": "P", "volume_mm3": 1000.0}]})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["mass_source"], "declared")
        self.assertAlmostEqual(rows[0]["mass_kg"], 0.0027, places=12)


if __name__ == "__main__":
    unittest.main()
