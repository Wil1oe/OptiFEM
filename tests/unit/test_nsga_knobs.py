"""T-120: optimization.nsga_pop / nsga_gens (D-005)."""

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
    spec = importlib.util.spec_from_file_location("run_study_t120", ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestNsgaKnobs(unittest.TestCase):
    def setUp(self):
        self.m = module()

    def test_defaults(self):
        self.assertEqual(self.m._resolve_nsga({}), (96, 150))
        self.assertEqual(self.m._resolve_nsga({"optimization": {}}), (96, 150))

    def test_override(self):
        self.assertEqual(self.m._resolve_nsga(
            {"optimization": {"nsga_pop": 128, "nsga_gens": 250}}), (128, 250))

    def test_floors_fall_back_with_warning(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            self.assertEqual(self.m._resolve_nsga(
                {"optimization": {"nsga_pop": 16, "nsga_gens": 20}}), (96, 150))
        text = buffer.getvalue()
        self.assertIn("nsga_pop", text)
        self.assertIn("nsga_gens", text)
        self.assertIn("WARNING", text)

    def test_invalid_values_fall_back(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.m._resolve_nsga(
                {"optimization": {"nsga_pop": "big", "nsga_gens": None}}), (96, 150))

    def test_at_the_floor_is_accepted(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            self.assertEqual(self.m._resolve_nsga(
                {"optimization": {"nsga_pop": 32, "nsga_gens": 50}}), (32, 50))
        self.assertEqual(buffer.getvalue(), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
