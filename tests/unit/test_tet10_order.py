"""T-230 (G-100): gmsh -> CalculiX tet10 node order and the C3D10 check.

gmsh numbers the last two mid-edge nodes of a 10-node tet 8=(3,2), 9=(3,1)
(0-based); CalculiX C3D10 uses 8=(1,3), 9=(2,3). Before T-230 the gmsh order
went to the check and the deck unchanged, so every real order-2 mesh looked
inverted and ccx rejected the deck (evidence T-230).
"""

import gzip
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, mesh as mesh_mod  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "tet10" / "connector_8mm_order2.msh.gz"
CORNERS = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 3.0, 0.0), (0.0, 0.0, 4.0)]
GMSH_EDGES = [(0, 1), (1, 2), (2, 0), (3, 0), (3, 2), (3, 1)]
CCX_EDGES = [(0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3)]


def mid(a, b):
    return tuple((a[i] + b[i]) / 2.0 for i in range(3))


def gmsh_tet10(corners=CORNERS):
    """Coordinates of nodes 1..10 written in gmsh's Tetrahedron10 order."""
    return list(corners) + [mid(corners[a], corners[b]) for a, b in GMSH_EDGES]


def msh22(coords, element_type=11):
    lines = ["$MeshFormat", "2.2 0 8", "$EndMeshFormat", "$Nodes", str(len(coords))]
    for index, xyz in enumerate(coords, 1):
        lines.append("%d %r %r %r" % ((index,) + tuple(xyz)))
    lines += ["$EndNodes", "$Elements", "1",
              "1 %d 2 0 1 %s" % (element_type, " ".join(str(i) for i in
                                                       range(1, len(coords) + 1))),
              "$EndElements"]
    return "\n".join(lines) + "\n"


def msh41(coords):
    count = len(coords)
    lines = ["$MeshFormat", "4.1 0 8", "$EndMeshFormat", "$Nodes",
             "1 %d 1 %d" % (count, count), "3 1 0 %d" % count]
    # core.mesh reads 4.1 node blocks as "tag x y z" lines (OptiFEM writes
    # msh2; the 4.1 element reader is what this test covers).
    lines += ["%d %r %r %r" % ((i,) + tuple(xyz)) for i, xyz in enumerate(coords, 1)]
    lines += ["$EndNodes", "$Elements", "1 1 1 1", "3 1 11 1",
              "1 " + " ".join(str(i) for i in range(1, count + 1)), "$EndElements"]
    return "\n".join(lines) + "\n"


def ccx_mesh(coords_ccx):
    nodes = {i: deck.Node(i, *xyz) for i, xyz in enumerate(coords_ccx, 1)}
    element = deck.Element(1, "C3D10", tuple(range(1, len(coords_ccx) + 1)))
    return deck.Mesh(nodes, {1: element})


def straight_ccx(corners=CORNERS):
    return list(corners) + [mid(corners[a], corners[b]) for a, b in CCX_EDGES]


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t230-tet10-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text)
        return path


class TestConvention(TempCase):
    def assert_ccx_order(self, mesh_data):
        element = mesh_data.elements[1]
        coords = [mesh_data.nodes[nid] for nid in element.nodes]
        for index, (a, b) in enumerate(CCX_EDGES, 4):
            expected = mid((coords[a].x, coords[a].y, coords[a].z),
                           (coords[b].x, coords[b].y, coords[b].z))
            got = (coords[index].x, coords[index].y, coords[index].z)
            self.assertEqual(got, expected, "mid node %d not on edge %s" % (index, (a, b)))

    def test_msh22_tet10_is_converted_to_ccx_order(self):
        mesh_data = mesh_mod.parse_msh(self.write("t.msh", msh22(gmsh_tet10())))
        self.assertEqual(mesh_data.elements[1].type, "C3D10")
        self.assertEqual(mesh_data.elements[1].nodes, (1, 2, 3, 4, 5, 6, 7, 8, 10, 9))
        self.assert_ccx_order(mesh_data)

    def test_msh41_tet10_is_converted_to_ccx_order(self):
        mesh_data = mesh_mod.parse_msh(self.write("t.msh", msh41(gmsh_tet10())))
        self.assertEqual(mesh_data.elements[1].nodes, (1, 2, 3, 4, 5, 6, 7, 8, 10, 9))
        self.assert_ccx_order(mesh_data)

    def test_mapping_round_trip_and_linear_types_untouched(self):
        conn = tuple(range(101, 111))
        once = mesh_mod.gmsh_to_ccx(11, conn)
        self.assertNotEqual(once, conn)
        self.assertEqual(mesh_mod.gmsh_to_ccx(11, once), conn)
        self.assertEqual(mesh_mod.gmsh_to_ccx(4, (1, 2, 3, 4)), (1, 2, 3, 4))
        self.assertEqual(sorted(mesh_mod.GMSH_TO_CCX[11]), list(range(10)))

    def test_linear_tet_unchanged(self):
        mesh_data = mesh_mod.parse_msh(self.write("t.msh", msh22(CORNERS, 4)))
        self.assertEqual(mesh_data.elements[1].nodes, (1, 2, 3, 4))


class TestDeterminant(unittest.TestCase):
    def test_straight_sided_is_positive_everywhere(self):
        mesh_data = ccx_mesh(straight_ccx())
        volume = mesh_mod._signed_tet_volume(*(mesh_data.nodes[i] for i in (1, 2, 3, 4)))
        self.assertGreater(volume, 0.0)
        for bary in mesh_mod.C3D10_POINTS:
            det = mesh_mod._c3d10_determinant(mesh_data, mesh_data.elements[1], bary)
            self.assertAlmostEqual(det, 6.0 * volume, places=9)
        mesh_mod.check_quality(mesh_data)

    def test_gmsh_order_unconverted_fails_the_check(self):
        # The G-100 cause: gmsh-ordered nodes read as CalculiX order.
        with self.assertRaises(mesh_mod.MeshError) as ctx:
            mesh_mod.check_quality(ccx_mesh(gmsh_tet10()))
        self.assertIn("high-order Jacobian", str(ctx.exception))

    def test_inverted_corners_fail(self):
        corners = [CORNERS[0], CORNERS[2], CORNERS[1], CORNERS[3]]
        with self.assertRaises(mesh_mod.MeshError) as ctx:
            mesh_mod.check_quality(ccx_mesh(straight_ccx(corners)))
        self.assertIn("nonpositive corner Jacobian", str(ctx.exception))

    def test_curved_inverted_mid_node_fails(self):
        coords = straight_ccx()
        # Push mid node (0,1) far past the opposite corners: folded element.
        coords[4] = (1.0, 4.0, 5.0)
        with self.assertRaises(mesh_mod.MeshError) as ctx:
            mesh_mod.check_quality(ccx_mesh(coords))
        self.assertIn("nonpositive high-order Jacobian", str(ctx.exception))
        self.assertIn("C3D10", str(ctx.exception))

    def test_mildly_curved_passes(self):
        coords = straight_ccx()
        coords[4] = (1.0, -0.1, 0.0)
        mesh_mod.check_quality(ccx_mesh(coords))


class TestRealFixture(TempCase):
    """An order-2 gmsh 4.13.1 mesh of the fixed bamboo-joint connector at 8 mm,
    made with the exact geo OptiFEM writes (fixture .geo beside it)."""

    def load(self):
        path = self.tmp / "connector.msh"
        path.write_bytes(gzip.decompress(FIXTURE.read_bytes()))
        return path

    def test_real_order2_mesh_passes(self):
        mesh_data = mesh_mod.parse_msh(self.load())
        self.assertEqual({e.type for e in mesh_data.elements.values()}, {"C3D10"})
        self.assertGreater(len(mesh_data.elements), 1000)
        mesh_mod.check_quality(mesh_data, 8.0)

    def test_real_mesh_read_in_gmsh_order_fails(self):
        mesh_data = mesh_mod.parse_msh(self.load())
        raw = {}
        for eid, element in mesh_data.elements.items():
            raw[eid] = deck.Element(eid, element.type,
                                    mesh_mod.gmsh_to_ccx(11, element.nodes))
        with self.assertRaises(mesh_mod.MeshError):
            mesh_mod.check_quality(deck.Mesh(mesh_data.nodes, raw))

    def test_real_mesh_with_one_folded_element_fails(self):
        mesh_data = mesh_mod.parse_msh(self.load())
        eid = sorted(mesh_data.elements)[len(mesh_data.elements) // 2]
        element = mesh_data.elements[eid]
        a, b, c, d = (mesh_data.nodes[n] for n in element.nodes[:4])
        # Mid node of edge (0,1) moved to the far side of the opposite face.
        far = deck.Node(element.nodes[4],
                        2.0 * (c.x + d.x) / 2.0 - (a.x + b.x) / 2.0 + (c.x - a.x),
                        2.0 * (c.y + d.y) / 2.0 - (a.y + b.y) / 2.0 + (c.y - a.y),
                        2.0 * (c.z + d.z) / 2.0 - (a.z + b.z) / 2.0 + (c.z - a.z))
        nodes = dict(mesh_data.nodes)
        nodes[far.id] = far
        with self.assertRaises(mesh_mod.MeshError) as ctx:
            mesh_mod.check_quality(deck.Mesh(nodes, mesh_data.elements))
        self.assertIn("C3D10", str(ctx.exception))

    def test_vtk_order_equals_ccx_order(self):
        # VTK_QUADRATIC_TETRA numbers mid nodes (0,1)(1,2)(0,2)(0,3)(1,3)(2,3),
        # the CalculiX order: the export needs no second mapping.
        self.assertEqual([tuple(sorted(edge)) for edge in CCX_EDGES],
                         [(0, 1), (1, 2), (0, 2), (0, 3), (1, 3), (2, 3)])


if __name__ == "__main__":
    unittest.main()
