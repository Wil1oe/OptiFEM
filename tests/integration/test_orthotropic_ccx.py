"""T-251 (G-016): orthotropic decks from core.deck solved by CalculiX 2.21.

(a) uniaxial tension of 1-element and 10x2x2 bars (C3D8, C3D10) along 1, 2
    and 3 gives E1, E2, E3 and the Poisson ratios within 0.5 %; material 1
    set along Y or Z with {'kind': 'axis'} gives E1 along that axis.
(b) a cantilever tube (CAD + gmsh order 2) with fibres along its axis is
    stiffer than with fibres across it by the Timoshenko ratio (2 %).
(c) the same tube along X and along a skew axis with 'cylinder_axis' gives
    the same tip deflection within 0.5 %; 'global' on the skew tube does
    not (the check can fail).
The single-element and bar decks are a few kB of memory; the tube solves go
through the T-223 launch guard on the real meminfo (a refusal is the
'memory guard refused' skip).
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import solve  # noqa: E402
from tests import envguard  # noqa: E402
from tests.integration import ortho_cases as oc  # noqa: E402

B = oc.BAMBOO
MODULI = (B["E1"], B["E2"], B["E3"])
NU = {(0, 1): B["nu12"], (0, 2): B["nu13"], (1, 2): B["nu23"],
      (1, 0): B["nu12"] * B["E2"] / B["E1"], (2, 0): B["nu13"] * B["E3"] / B["E1"],
      (2, 1): B["nu23"] * B["E3"] / B["E2"]}


def freecad_available():
    try:
        import FreeCAD  # noqa: F401
        import Part  # noqa: F401
    except Exception:
        return False
    return True


@unittest.skipUnless(solve.find_ccx(), "ccx not available")
class TestTension(unittest.TestCase):
    def setUp(self):
        self.tmp = oc.scratch("t251-tension-")

    def tearDown(self):
        oc.cleanup(self.tmp)

    def test_moduli_and_poisson_along_1_2_3(self):
        for etype in ("C3D8", "C3D10"):
            for bar in (False, True):
                for axis in range(3):
                    grid = [1, 1, 1] if not bar else [2, 2, 2]
                    if bar:
                        grid[axis] = 10
                    with self.subTest(etype=etype, grid=grid, axis=axis + 1):
                        out = oc.tension_case(axis, self.tmp / ("%s-%d-%d" % (etype, bar, axis)),
                                              etype, tuple(grid))
                        self.assertAlmostEqual(out["E"] / MODULI[axis], 1.0, delta=0.005)
                        for lateral, value in out["nu"].items():
                            self.assertAlmostEqual(value / NU[(axis, lateral)], 1.0,
                                                   delta=0.005)

    def test_axis_kind_puts_e1_along_the_direction(self):
        for direction, axis in (([0, 1, 0], 1), ([0, 0, 1], 2)):
            with self.subTest(direction=direction):
                out = oc.tension_case(axis, self.tmp / ("dir-%d" % axis), "C3D8", (1, 1, 1),
                                      direction=direction)
                self.assertAlmostEqual(out["E"] / B["E1"], 1.0, delta=0.005)
                self.assertIn("ORIENTATION=OR_BAR", out["deck"])


@unittest.skipUnless(solve.find_ccx(), "ccx not available")
@unittest.skipUnless(freecad_available(), "needs FreeCAD (Part) and gmsh")
class TestTube(unittest.TestCase):
    OD, ID, L, SIZE, P = 40.0, 30.0, 400.0, 6.0, 100.0

    @classmethod
    def setUpClass(cls):
        cls.tmp = oc.scratch("t251-tube-")
        cls.results = {}
        with envguard.guard_as_skip():
            for tag, axis, material_axis in (
                    ("x_cyl", (1, 0, 0), {"kind": "cylinder_axis"}),
                    ("x_fibre_y", (1, 0, 0), {"kind": "axis", "direction": [0, 1, 0]}),
                    ("skew_cyl", (1, 2, 2), {"kind": "cylinder_axis"}),
                    ("skew_global", (1, 2, 2), None)):
                cls.results[tag] = oc.tube_case(
                    cls.tmp / tag, axis=axis, material_axis=material_axis,
                    outer_d=cls.OD, inner_d=cls.ID, length=cls.L, size=cls.SIZE, load=cls.P)

    @classmethod
    def tearDownClass(cls):
        oc.cleanup(cls.tmp)

    def test_cylinder_axis_found_from_cad(self):
        self.assertEqual(self.results["x_cyl"]["direction"], [1.0, 0.0, 0.0])
        for a, b in zip(self.results["skew_cyl"]["direction"], (1 / 3, 2 / 3, 2 / 3)):
            self.assertAlmostEqual(a, b, places=9)

    def test_fibre_direction_stiffness_ratio(self):
        axial = oc.timoshenko_tip(self.P, self.L, self.OD, self.ID, B["E1"], B["G12"])[0]
        across = oc.timoshenko_tip(self.P, self.L, self.OD, self.ID, B["E2"], B["G23"])[0]
        ratio = self.results["x_fibre_y"]["tip"] / self.results["x_cyl"]["tip"]
        self.assertAlmostEqual(ratio / (across / axial), 1.0, delta=0.02)
        self.assertAlmostEqual(self.results["x_cyl"]["tip"] / axial, 1.0, delta=0.02)

    def test_rotation_invariance(self):
        x_tip = self.results["x_cyl"]["tip"]
        self.assertAlmostEqual(self.results["skew_cyl"]["tip"] / x_tip, 1.0, delta=0.005)
        # the check can fail: global axes on the skew tube are 5x+ softer
        self.assertGreater(self.results["skew_global"]["tip"] / x_tip, 5.0)


if __name__ == "__main__":
    unittest.main()
