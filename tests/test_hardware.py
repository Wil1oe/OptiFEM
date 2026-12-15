#!/usr/bin/env python3
"""S0 hardware-probe gate.

    freecadcmd tests/test_hardware.py
    python3 tests/test_hardware.py

The probe is stdlib-only, so this runs under either interpreter.
"""

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = ROOT / "Mod"
ADDON_DIR = MOD_DIR / "OptiFEM"
for path in (str(MOD_DIR), str(ADDON_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from OptiFEM.core.hardware import Hardware, probe, recommend  # noqa: E402

GIB = 1024 ** 3


class HardwareProbeTest(unittest.TestCase):
    def test_probe_returns_cores(self):
        hw = probe()
        self.assertIsInstance(hw.cores, int)
        self.assertGreaterEqual(hw.cores, 1)

    def test_probe_returns_ram(self):
        hw = probe()
        self.assertIsInstance(hw.ram_bytes, int)
        self.assertGreater(hw.ram_bytes, 0)
        self.assertGreater(hw.ram_gb, 0.0)

    def test_worker_recommendation_range(self):
        settings = recommend()
        self.assertGreaterEqual(settings.workers, 1)
        self.assertLessEqual(settings.workers, 32)

    def test_worker_recommendation_formula(self):
        hw = probe()
        settings = recommend(hw)
        by_ram = int(math.floor(hw.ram_gb / 4.0))
        expected = max(1, min(32, min(hw.cores - 1, by_ram)))
        self.assertEqual(settings.workers, expected)

    def test_doe_samples_bounds(self):
        settings = recommend()
        self.assertGreaterEqual(settings.doe_samples, 40)
        self.assertLessEqual(settings.doe_samples, 200)

    def test_doe_samples_follow_variables(self):
        hw = Hardware(cores=8, ram_bytes=16 * GIB)
        self.assertEqual(recommend(hw, model_size=0).doe_samples, 40)
        self.assertEqual(recommend(hw, model_size=10).doe_samples, 100)
        self.assertEqual(recommend(hw, model_size=50).doe_samples, 200)

    def test_small_and_large_machines_clamp(self):
        small = Hardware(cores=1, ram_bytes=2 * GIB)
        large = Hardware(cores=64, ram_bytes=512 * GIB)
        self.assertEqual(recommend(small).workers, 1)
        self.assertEqual(recommend(large).workers, 32)


if __name__ == "__main__":
    unittest.main(verbosity=2)
