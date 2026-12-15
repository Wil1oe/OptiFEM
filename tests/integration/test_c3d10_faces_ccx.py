"""T-231 (G-111): contacts.FACE_NODES["C3D10"] checked against CalculiX itself.

One straight C3D10 element, a pressure (*DLOAD, P1..P4) on one face at a
time, the four nodes NOT on that face (per OptiFEM's table) fixed: the
opposite corner and its three mid-edge nodes are not coplanar, so the
element is held, and the loaded nodes stay free (ccx reports RF as the
internal force, so load on a constrained DOF would not show). The total
reaction is then the resultant of the pressure CalculiX applied on ITS face
number, pressure x area x that face's outward normal, and must equal the
value computed from the face OptiFEM's table gives for the same number: a
wrong face table (or winding) gives another vector, and if the table named
other nodes, loaded nodes would be fixed and the reaction would fall short.

C3D4 cannot be posed this way (one off-face node leaves the tet free to
rotate); its table equals the C3D10 corner faces, which this test checks
through ccx (unit test test_c3d10_corners_equal_the_c3d4_table).
One element: no memory to speak of.
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, extract, solve  # noqa: E402

CORNERS = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 3.0, 0.0), (0.0, 0.0, 4.0)]
# CalculiX C3D10 mid-edge nodes 5..10 (0-based corner pairs).
EDGES = [(0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3)]
PRESSURE = 2.0


def coords(element_type):
    points = list(CORNERS)
    if element_type == "C3D10":
        for a, b in EDGES:
            points.append(tuple((CORNERS[a][i] + CORNERS[b][i]) / 2.0 for i in range(3)))
    return points


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def deck_text(element_type, face_number):
    points = coords(element_type)
    table = contacts.FACE_NODES[element_type][face_number - 1]
    fixed = [index + 1 for index in range(len(points)) if index not in table]
    lines = ["*HEADING", "T-231 %s face S%d" % (element_type, face_number), "*NODE"]
    for index, point in enumerate(points, 1):
        lines.append("%d, %r, %r, %r" % ((index,) + tuple(point)))
    lines += ["*ELEMENT, TYPE=%s, ELSET=EALL" % element_type,
              "1, " + ", ".join(str(i) for i in range(1, len(points) + 1)),
              "*NSET, NSET=FIX", ", ".join(str(n) for n in fixed),
              "*MATERIAL, NAME=M", "*ELASTIC", "1000.0, 0.3",
              "*SOLID SECTION, ELSET=EALL, MATERIAL=M",
              "*STEP", "*STATIC", "*BOUNDARY", "FIX, 1, 3, 0.0",
              "*DLOAD", "1, P%d, %r" % (face_number, PRESSURE),
              "*NODE FILE", "U, RF", "*NODE PRINT, NSET=FIX, TOTALS=ONLY", "RF",
              "*END STEP"]
    return "\n".join(lines) + "\n"


@unittest.skipUnless(solve.find_ccx(), "ccx not available")
class TestFacesAgainstCalculix(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t231-faces-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reaction(self, element_type, face_number):
        run = self.tmp / ("%s-s%d" % (element_type, face_number))
        run.mkdir()
        inp = run / "job.inp"
        inp.write_text(deck_text(element_type, face_number))
        solved = solve.run(inp, run, timeout=300, threads=1)
        self.assertTrue(solved.ok, solved.diagnostic or solved.stderr)
        return extract.total_force(extract.parse_dat(solved.dat), "FIX")

    def check(self, element_type):
        points = coords(element_type)
        for number, table in enumerate(contacts.FACE_NODES[element_type], 1):
            p0, p1, p2 = (points[table[0]], points[table[1]], points[table[2]])
            area_normal = cross(tuple(p1[i] - p0[i] for i in range(3)),
                                tuple(p2[i] - p0[i] for i in range(3)))
            expected = tuple(PRESSURE * 0.5 * value for value in area_normal)
            got = self.reaction(element_type, number)
            for axis in range(3):
                self.assertAlmostEqual(
                    got[axis], expected[axis], delta=1e-6 * (1.0 + abs(expected[axis])),
                    msg="%s S%d: reaction %r, expected %r"
                        % (element_type, number, got, expected))

    def test_c3d10_faces_s1_to_s4(self):
        self.check("C3D10")


if __name__ == "__main__":
    unittest.main(verbosity=2)
