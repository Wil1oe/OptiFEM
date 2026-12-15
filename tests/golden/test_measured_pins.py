"""Golden pins: recorded M3 cantilever measurements.

Regression pins of values already accepted, not new physics targets. They run
on any host (no FreeCAD needed) because the inputs are frozen artifacts
committed under tests/fixtures/golden. The S3 contact and S6 reference pins
were retired in T-220 (their fixtures were deleted with all S0-S6 files in
T-206); the bamboo-joint pins in test_bamboo_pins.py replace them.
"""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "golden"


def load(name):
    return json.loads((GOLDEN / name).read_text())


class TestM3CantileverPin(unittest.TestCase):
    def test_recorded_values_match_pins_within_tolerance(self):
        artifact = load("m3_cantilever/result.json")
        expected = load("m3_cantilever/expected.json")
        for key, pin in expected["values"].items():
            value = artifact["values"][key]
            tolerance = expected["tolerances"][key]
            self.assertAlmostEqual(value, pin, delta=abs(pin) * tolerance + tolerance,
                                   msg="%s drifted: %r vs pin %r" % (key, value, pin))

    def test_mesh_pin_and_reference_error(self):
        artifact = load("m3_cantilever/result.json")
        expected = load("m3_cantilever/expected.json")
        self.assertEqual(artifact["mesh"]["elements"], 977371)
        self.assertEqual(artifact["mesh"]["nodes"], 200014)
        disp_error = abs(artifact["values"]["max_displacement_mm"] -
                         expected["reference"]["max_displacement_mm"]) / expected["reference"]["max_displacement_mm"]
        stress_error = abs(artifact["values"]["max_stress_mpa"] -
                           expected["reference"]["max_stress_mpa"]) / expected["reference"]["max_stress_mpa"]
        self.assertLess(disp_error, 0.005, "displacement error vs 1.063 mm reference")
        self.assertLess(stress_error, 0.05, "stress error vs 167.5 MPa reference")

    def test_reaction_balances_applied_load(self):
        artifact = load("m3_cantilever/result.json")
        expected = load("m3_cantilever/expected.json")
        applied = expected["reference"]["load_N"]
        reaction = artifact["values"]["reaction_N"]
        self.assertLess(abs(abs(reaction) - applied) / applied, 1e-4,
                        "reaction %r vs applied %r" % (reaction, applied))


if __name__ == "__main__":
    unittest.main(verbosity=2)
