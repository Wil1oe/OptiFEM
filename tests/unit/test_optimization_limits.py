"""T-115: optimization.limits override (D-003), fallback and invalid handling."""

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
    spec = importlib.util.spec_from_file_location("run_study_t115", ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestLimits(unittest.TestCase):
    def setUp(self):
        self.m = module()

    def test_override_is_used(self):
        disp, stress = self.m._resolve_limits(
            {"optimization": {"limits": {"max_displacement_mm": 5.0,
                                         "max_stress_mpa": 30.0}}})
        self.assertEqual((disp, stress), (5.0, 30.0))

    def test_missing_limits_fall_back(self):
        disp, stress = self.m._resolve_limits({})
        self.assertEqual((disp, stress), (self.m.DISP_LIMIT_MM, self.m.STRESS_LIMIT_MPA))

    def test_invalid_values_warn_and_fall_back(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            disp, stress = self.m._resolve_limits(
                {"optimization": {"limits": {"max_displacement_mm": 0,
                                             "max_stress_mpa": "abc"}}})
        self.assertEqual((disp, stress), (self.m.DISP_LIMIT_MM, self.m.STRESS_LIMIT_MPA))
        text = buffer.getvalue()
        self.assertIn("max_displacement_mm", text)
        self.assertIn("max_stress_mpa", text)
        self.assertIn("WARNING", text)

    def test_negative_and_nan_rejected(self):
        with redirect_stderr(io.StringIO()):
            disp, stress = self.m._resolve_limits(
                {"optimization": {"limits": {"max_displacement_mm": -3,
                                             "max_stress_mpa": float("nan")}}})
        self.assertEqual((disp, stress), (self.m.DISP_LIMIT_MM, self.m.STRESS_LIMIT_MPA))

    def test_partial_override(self):
        disp, stress = self.m._resolve_limits(
            {"optimization": {"limits": {"max_stress_mpa": 30.0}}})
        self.assertEqual(disp, self.m.DISP_LIMIT_MM)
        self.assertEqual(stress, 30.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
