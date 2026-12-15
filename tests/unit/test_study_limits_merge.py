"""T-165: saving the study must never drop the Constraints limits."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import study as study_mod

FIXTURE = ROOT / "tests" / "fixtures" / "study_small" / "study.json"


def payload(optimization=None):
    base = json.loads(FIXTURE.read_text())
    if optimization is not None:
        base["optimization"] = optimization
    return base


class TestLimitsMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t165-merge-"))
        self.path = self.tmp / "study.json"
        self.limits = {"max_displacement_mm": 1.25, "max_stress_mpa": 166.6667,
                       "stress_source": {"mode": "yield",
                                         "material": "Alloy250", "fos": 1.5}}
        study_mod.save(self.path, payload({"limits": self.limits}))

    def test_study_save_without_optimization_keeps_limits(self):
        study_mod.save(self.path, payload())
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["optimization"]["limits"], self.limits)

    def test_study_save_with_empty_block_keeps_limits(self):
        study_mod.save(self.path, payload({}))
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["optimization"]["limits"], self.limits)

    def test_zeroed_limits_do_not_overwrite_saved_values(self):
        study_mod.save(self.path, payload({"limits": {
            "max_displacement_mm": 0, "max_stress_mpa": 0}}))
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["optimization"]["limits"]["max_displacement_mm"], 1.25)
        self.assertEqual(stored["optimization"]["limits"]["max_stress_mpa"], 166.6667)

    def test_new_limits_win_and_source_survives(self):
        study_mod.save(self.path, payload({"limits": {
            "max_displacement_mm": 4.0, "max_stress_mpa": 80.0}}))
        stored = json.loads(self.path.read_text())
        limits = stored["optimization"]["limits"]
        self.assertEqual(limits["max_displacement_mm"], 4.0)
        self.assertEqual(limits["stress_source"], self.limits["stress_source"])


if __name__ == "__main__":
    unittest.main()
