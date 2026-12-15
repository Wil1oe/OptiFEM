"""T-117: optimization.min_pareto_points (D-004)."""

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


def module():
    spec = importlib.util.spec_from_file_location("run_study_t117", ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMinPareto(unittest.TestCase):
    def setUp(self):
        self.m = module()

    def test_default_is_five(self):
        self.assertEqual(self.m._resolve_min_pareto({}), 5)
        self.assertEqual(self.m._resolve_min_pareto({"optimization": {}}), 5)

    def test_override_used(self):
        self.assertEqual(self.m._resolve_min_pareto(
            {"optimization": {"min_pareto_points": 3}}), 3)

    def test_invalid_falls_back(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.m._resolve_min_pareto(
                {"optimization": {"min_pareto_points": "abc"}}), 5)

    def test_one_is_accepted_with_explicit_warning(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            value = self.m._resolve_min_pareto({"optimization": {"min_pareto_points": 1}})
        self.assertEqual(value, 1)
        text = buffer.getvalue()
        self.assertIn("WARNING", text)
        self.assertIn("single non-dominated candidate", text)

    def test_zero_falls_back(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.m._resolve_min_pareto(
                {"optimization": {"min_pareto_points": 0}}), 5)

    def test_fast_path_picks_min_mass_feasible(self):
        # limits: 4e-5 mm / 1 MPa by default, so use values well under them
        mass = [3.0, 2.0, 1.0]
        stress = [0.1, 0.2, 5.0]        # last is over the 1 MPa limit
        disp = [1e-6, 1e-6, 1e-6]
        index, chosen_mass = self.m._select_fast_candidate(mass, stress, disp)
        self.assertEqual(index, 1)
        self.assertEqual(chosen_mass, 2.0)

    def test_fast_path_skips_infeasible_displacement(self):
        index, _ = self.m._select_fast_candidate([1.0, 2.0], [0.1, 0.1],
                                                 [1.0, 1e-6])
        self.assertEqual(index, 1)

    def test_fast_path_none_when_nothing_feasible(self):
        self.assertIsNone(self.m._select_fast_candidate([1.0], [9.0], [9.0]))

    def test_fast_path_does_not_call_nsga(self):
        calls = []
        original = self.m._nsga_surrogate
        self.m._nsga_surrogate = lambda *a, **k: calls.append("nsga")
        try:
            self.m._select_fast_candidate([1.0], [0.1], [1e-6])
        finally:
            self.m._nsga_surrogate = original
        self.assertEqual(calls, [])

    def test_fast_path_values_keep_real_dimensions(self):
        study = {"parameters": [
            {"id": "Tube_OD", "type": "continuous", "min": 13.0, "max": 15.0,
             "active": True, "binding": {"kind": "property", "object": "Outer",
                                          "property": "Radius"}},
            {"id": "Tube_Wall", "type": "continuous", "min": 9.6, "max": 10.05,
             "active": True, "binding": {"kind": "property", "object": "Inner",
                                           "property": "Radius"}},
            {"id": "Plug_Height", "type": "continuous", "min": 15.0, "max": 25.0,
             "active": True, "binding": {"kind": "property", "object": "Plug",
                                           "property": "Height"}}]}
        from OptiFEM.core import parameters
        space = parameters.build_space(study)
        values = {"Tube_OD": 14.446, "Tube_Wall": 9.984, "Plug_Height": 19.2}
        norm = self.m._norm_from_values(space, values)
        self.assertTrue(all(0.0 <= c <= 1.0 for c in norm))
        round_trip = self.m._values_from_norm(space, norm)
        for name, value in values.items():
            self.assertAlmostEqual(round_trip[name], value, places=6)

    def test_min_wall_uses_outer_min_minus_inner_max(self):
        study = {"parameters": [
            {"id": "Tube_OD", "min": 13.0, "max": 15.0, "active": True},
            {"id": "Tube_Wall", "min": 9.6, "max": 10.05, "active": True}]}
        self.assertAlmostEqual(self.m._min_wall_mm(study), 2.95, places=6)
        self.assertIsNone(self.m._min_wall_mm({"parameters": []}))

    def test_retry_replaces_mesh_error_records(self):
        good = {"ok": True, "values": {"A": 1.0}, "result": {}}
        bad = {"ok": False, "values": {"A": 2.0},
               "result": {"error": {"type": "MeshError", "message": "x"}}}
        other = {"ok": False, "values": {"A": 3.0},
                 "result": {"error": {"type": "ValueError", "message": "y"}}}
        records = [good, bad, other]

        def rerun(values):
            self.assertEqual(values, [{"A": 2.0}])
            return [{"ok": True, "values": {"A": 2.0}, "result": {}}]

        result, fallback, replaced = self.m._retry_mesh_failures(records, rerun)
        self.assertTrue(fallback)
        self.assertEqual(replaced, [1])
        self.assertTrue(result[1]["ok"])
        self.assertFalse(result[2]["ok"])

    def test_retry_keeps_record_when_retry_also_fails(self):
        bad = {"ok": False, "values": {"A": 2.0},
               "result": {"error": {"type": "MeshError", "message": "x"}}}
        same = {"ok": False, "values": {"A": 2.0},
                "result": {"error": {"type": "MeshError", "message": "still"}}}
        result, fallback, replaced = self.m._retry_mesh_failures(
            [bad], lambda values: [same])
        self.assertFalse(fallback)
        self.assertEqual(replaced, [])
        self.assertTrue(self.m._mesh_error(result[0]))

    def test_retry_noop_without_mesh_errors(self):
        records, fallback, replaced = self.m._retry_mesh_failures(
            [{"ok": True, "values": {"A": 1.0}, "result": {}}], None)
        self.assertFalse(fallback)
        self.assertEqual(replaced, [])

    def test_mass_uses_kg_per_m3_and_mm3(self):
        # 17905.7 mm3 at 630 kg/m3 -> 0.011280591 kg
        study = {"material": {"density": 630.0},
                 "parts": [{"name": "Tube", "volume_mm3": 17905.7}]}
        self.assertAlmostEqual(self.m._mass_from_values({"Tube_OD": 14}, study),
                               0.011280591, places=9)

    def test_mass_sums_two_parts(self):
        study = {"material": {"density": 630.0},
                 "parts": [{"name": "Tube", "volume_mm3": 17905.7},
                           {"name": "Plug", "volume_mm3": 6283.2}]}
        expected = (17905.7 + 6283.2) * 630.0 * 1e-9
        self.assertAlmostEqual(self.m._mass_from_values({}, study), expected, places=9)

    def test_mass_box_convention_uses_mm3(self):
        study = {"material": {"density": 2700.0}, "parts": []}
        values = {"Length": 20.0, "Width": 20.0, "Height": 20.0}
        self.assertAlmostEqual(self.m._mass_from_values(values, study),
                               8000.0 * 2700.0 * 1e-9, places=9)

    def test_mass_unknown_is_zero(self):
        self.assertEqual(self.m._mass_from_values({"X": 1}, {"material": {"density": 2.0}}), 0.0)

    def test_infill_rounds_default_and_override(self):
        self.assertEqual(self.m._resolve_infill_rounds({}), 2)
        self.assertEqual(self.m._resolve_infill_rounds(
            {"optimization": {"infill_rounds": 0}}), 0)
        self.assertEqual(self.m._resolve_infill_rounds(
            {"optimization": {"infill_rounds": 3}}), 3)

    def test_invalid_infill_rounds_falls_back(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.m._resolve_infill_rounds(
                {"optimization": {"infill_rounds": -1}}), 2)
            self.assertEqual(self.m._resolve_infill_rounds(
                {"optimization": {"infill_rounds": "x"}}), 2)

    def test_single_point_forces_zero_infill(self):
        self.assertEqual(self.m._effective_infill_rounds(1, 2), (0, True))
        self.assertEqual(self.m._effective_infill_rounds(1, 0), (0, False))
        self.assertEqual(self.m._effective_infill_rounds(3, 2), (2, False))
        self.assertEqual(self.m._effective_infill_rounds(5, 0), (0, False))

    @unittest.skipUnless(__import__("importlib").util.find_spec("numpy"),
                         "numpy not available on this interpreter")
    def test_knee_of_single_point_is_zero(self):
        self.assertEqual(self.m._knee([[1.0, 2.0]])[0], 0)

    def test_below_five_warns(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            value = self.m._resolve_min_pareto({"optimization": {"min_pareto_points": 4}})
        self.assertEqual(value, 4)
        self.assertIn("WARNING", buffer.getvalue())
        self.assertIn("min_pareto_points", buffer.getvalue())

    def test_five_does_not_warn(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            self.assertEqual(self.m._resolve_min_pareto(
                {"optimization": {"min_pareto_points": 5}}), 5)
        self.assertEqual(buffer.getvalue(), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
