"""T-231 (G-111): C3D10 contact faces S1..S4 in the CalculiX node order.

Before T-231 contacts.FACE_NODES["C3D10"] was a 6-face table with node
indices up to 15, so boundary_faces raised IndexError for every 10-node
element and no order-2 study with a contact pair could run.

CalculiX tetrahedron faces (manual, C3D4 and C3D10; 1-based corners):
face 1: 1-2-3, face 2: 1-4-2, face 3: 2-4-3, face 4: 3-4-1; C3D10 mid-edge
nodes 5..10 on the edges 1-2, 2-3, 3-1, 1-4, 2-4, 3-4. The tests derive the
expected faces from that definition and from the geometry (a mid node lies
between the corners it belongs to), not from a copied tuple.
"""

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, deck, mesh as mesh_mod, targets  # noqa: E402

# CalculiX manual, 1-based.
CCX_TET_FACES = {1: (1, 2, 3), 2: (1, 4, 2), 3: (2, 4, 3), 4: (3, 4, 1)}
CCX_C3D10_EDGES = {5: (1, 2), 6: (2, 3), 7: (3, 1), 8: (1, 4), 9: (2, 4), 10: (3, 4)}
CORNERS = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 3.0, 0.0), (0.0, 0.0, 4.0)]


def mid(a, b):
    return tuple((a[i] + b[i]) / 2.0 for i in range(3))


def sub(a, b):
    return tuple(a[i] - b[i] for i in range(3))


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def dot(a, b):
    return sum(a[i] * b[i] for i in range(3))


def tet10_coords(corners):
    """Node coordinates 1..10 in the CalculiX C3D10 order."""
    coords = list(corners)
    for node in sorted(CCX_C3D10_EDGES):
        a, b = CCX_C3D10_EDGES[node]
        coords.append(mid(corners[a - 1], corners[b - 1]))
    return coords


def add_tet10(mesh, element_id, corner_ids, part=None):
    """Add a straight tet10 on existing corner nodes, sharing mid nodes."""
    by_point = {(n.x, n.y, n.z): n.id for n in mesh.nodes.values()}
    ids = list(corner_ids)
    for node in sorted(CCX_C3D10_EDGES):
        a, b = CCX_C3D10_EDGES[node]
        na, nb = mesh.nodes[corner_ids[a - 1]], mesh.nodes[corner_ids[b - 1]]
        point = mid((na.x, na.y, na.z), (nb.x, nb.y, nb.z))
        if point not in by_point:
            new = max(mesh.nodes) + 1
            mesh.nodes[new] = deck.Node(new, *point)
            by_point[point] = new
        ids.append(by_point[point])
    mesh.elements[element_id] = deck.Element(element_id, "C3D10", tuple(ids))
    if part:
        mesh.add_element_set(part, [element_id])
        mesh.add_node_set(part, ids)
    return ids


def single_tet10(corners=CORNERS):
    mesh = deck.Mesh(nodes={}, elements={})
    for index, xyz in enumerate(corners, 1):
        mesh.nodes[index] = deck.Node(index, *xyz)
    add_tet10(mesh, 1, [1, 2, 3, 4], part="A")
    return mesh


def xyz(mesh, node_id):
    node = mesh.nodes[node_id]
    return (node.x, node.y, node.z)


class TestFaceTable(unittest.TestCase):
    def test_table_follows_the_calculix_definition(self):
        faces = contacts.FACE_NODES["C3D10"]
        self.assertEqual(len(faces), 4)
        for number, face in enumerate(faces, 1):
            self.assertEqual(len(face), 6)
            self.assertTrue(all(0 <= index <= 9 for index in face))
            corners = set(face[:3])
            self.assertEqual(corners, {n - 1 for n in CCX_TET_FACES[number]})
            # Exactly the three mid nodes whose edge lies in this face.
            expected = {node - 1 for node, edge in CCX_C3D10_EDGES.items()
                        if {edge[0] - 1, edge[1] - 1} <= corners}
            self.assertEqual(set(face[3:]), expected)
            # Each mid node sits between the corners it follows in the tuple.
            a, b, c = face[:3]
            for mid_index, edge in zip(face[3:], ((a, b), (b, c), (c, a))):
                self.assertEqual({n - 1 for n in CCX_C3D10_EDGES[mid_index + 1]},
                                 set(edge))

    def test_c3d10_corners_equal_the_c3d4_table(self):
        self.assertEqual(tuple(face[:3] for face in contacts.FACE_NODES["C3D10"]),
                         contacts.FACE_NODES["C3D4"])

    def test_c3d4_and_c3d8_are_unchanged(self):
        self.assertEqual(contacts.FACE_NODES["C3D4"],
                         ((0, 2, 1), (0, 1, 3), (1, 2, 3), (2, 0, 3)))
        self.assertEqual(contacts.FACE_NODES["C3D8"],
                         ((0, 1, 2, 3), (4, 7, 6, 5), (0, 4, 5, 1),
                          (1, 5, 6, 2), (2, 6, 7, 3), (3, 7, 4, 0)))
        # Same node sets as the face numbering core/mesh uses for C3D4.
        for number, face in enumerate(contacts.FACE_NODES["C3D4"], 1):
            self.assertEqual(set(face), set(mesh_mod.TET_FACES[number]))


class TestBoundaryFaces(unittest.TestCase):
    def test_single_tet10_has_four_faces_with_six_nodes_and_outward_normals(self):
        mesh = single_tet10()
        mesh_mod.check_quality(mesh)          # positively oriented, valid C3D10
        element = mesh.elements[1]
        owners = contacts.boundary_faces(mesh, {1})
        self.assertEqual(len(owners), 4)
        self.assertEqual(sorted(owners.values()), [(1, 1), (1, 2), (1, 3), (1, 4)])
        centroid = tuple(sum(c[i] for c in CORNERS) / 4.0 for i in range(3))
        for face_nodes, (_eid, number) in owners.items():
            self.assertEqual(len(face_nodes), 6)
            table = contacts.FACE_NODES["C3D10"][number - 1]
            ids = [element.nodes[index] for index in table]
            self.assertEqual(set(ids), set(face_nodes))
            p0, p1, p2 = (xyz(mesh, ids[0]), xyz(mesh, ids[1]), xyz(mesh, ids[2]))
            normal = cross(sub(p1, p0), sub(p2, p0))
            # Outward: away from the centroid (and from the opposite corner).
            self.assertGreater(dot(normal, sub(p0, centroid)), 0.0)
            # All six nodes lie in the face plane; the mids are edge midpoints.
            for node_id in ids:
                self.assertAlmostEqual(dot(normal, sub(xyz(mesh, node_id), p0)), 0.0)
            for mid_id, (a, b) in zip(ids[3:], ((0, 1), (1, 2), (2, 0))):
                self.assertEqual(xyz(mesh, mid_id),
                                 mid(xyz(mesh, ids[a]), xyz(mesh, ids[b])))
        self.assertEqual(contacts.boundary_nodes(mesh, {1}), list(range(1, 11)))

    def test_two_tet10_patch_drops_the_shared_face(self):
        mesh = single_tet10()
        mesh.nodes[20] = deck.Node(20, 2.0, 3.0, 4.0)
        # Shares the face of nodes 2, 3, 4 (S3 of element 1) with element 1.
        add_tet10(mesh, 2, [2, 3, 4, 20], part="A")
        mesh_mod.check_quality(mesh)
        owners = contacts.boundary_faces(mesh, {1, 2})
        self.assertEqual(len(owners), 6)
        shared = frozenset(mesh.elements[1].nodes[i]
                           for i in contacts.FACE_NODES["C3D10"][2])
        self.assertEqual(len(shared), 6)
        self.assertNotIn(shared, owners)
        self.assertNotIn((1, 3), owners.values())
        self.assertEqual(sorted(o for o in owners.values() if o[0] == 1),
                         [(1, 1), (1, 2), (1, 4)])
        self.assertEqual(len([o for o in owners.values() if o[0] == 2]), 3)

    def test_c3d4_boundary_faces_unchanged(self):
        mesh = deck.Mesh(nodes={i: deck.Node(i, *xyz_) for i, xyz_ in
                                enumerate(CORNERS, 1)},
                         elements={1: deck.Element(1, "C3D4", (1, 2, 3, 4))})
        owners = contacts.boundary_faces(mesh, {1})
        self.assertEqual(owners, {frozenset((1, 3, 2)): (1, 1),
                                  frozenset((1, 2, 4)): (1, 2),
                                  frozenset((2, 3, 4)): (1, 3),
                                  frozenset((3, 1, 4)): (1, 4)})


def two_stacked_tet10():
    """Two tets meeting on the plane z = 0 (A below, B above), each its own
    part with its own nodes."""
    mesh = deck.Mesh(nodes={}, elements={})
    a = [(0.0, 0.0, 0.0), (0.0, 3.0, 0.0), (2.0, 0.0, 0.0), (0.0, 0.0, -4.0)]
    b = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 3.0, 0.0), (0.0, 0.0, 4.0)]
    for offset, corners, part, eid in ((0, a, "A", 1), (100, b, "B", 2)):
        ids = []
        for index, point in enumerate(tet10_coords(corners), 1):
            mesh.nodes[offset + index] = deck.Node(offset + index, *point)
            ids.append(offset + index)
        mesh.elements[eid] = deck.Element(eid, "C3D10", tuple(ids))
        mesh.add_element_set(part, [eid])
        mesh.add_node_set(part, ids)
    return mesh


def part_mesh(mesh, part):
    return deck.Mesh(nodes={n: mesh.nodes[n] for n in mesh.node_sets[part]},
                     elements={e: mesh.elements[e] for e in mesh.element_sets[part]})


def fake_doc(*names):
    def obj(name):
        shape = types.SimpleNamespace(Solids=[types.SimpleNamespace(Volume=4.0)])
        return types.SimpleNamespace(Name=name, TypeId="Part::Feature", Shape=shape,
                                     material="", OptiFEM_Material="")
    return types.SimpleNamespace(Objects=[obj(name) for name in names],
                                 getObject=lambda name: None)


class TestContactCards(unittest.TestCase):
    def setUp(self):
        self.mesh = two_stacked_tet10()
        mesh_mod.check_quality(self.mesh)
        self.meshes = {"A": part_mesh(self.mesh, "A"), "B": part_mesh(self.mesh, "B")}

    def test_proximity_pairs_all_six_interface_nodes(self):
        result = contacts.mesh_proximity(self.meshes["A"], self.meshes["B"], 0.01)
        self.assertEqual(len(result["node_pairs"]), 6)   # 3 corners + 3 mid-edge
        on_plane = lambda mesh, nid: abs(mesh.nodes[nid].z) < 1e-12  # noqa: E731
        for node_a, node_b, distance in result["node_pairs"]:
            self.assertEqual(distance, 0.0)
            self.assertTrue(on_plane(self.mesh, node_a) and on_plane(self.mesh, node_b))
        for key, eid in (("faces_a", 1), ("faces_b", 2)):
            self.assertTrue(result[key])
            for element_id, face in result[key]:
                self.assertEqual(element_id, eid)
                self.assertIn(face, (1, 2, 3, 4))
        # The face in the interface plane is S1 of both (corners 1, 2, 3).
        self.assertIn((1, 1), result["faces_a"])
        self.assertIn((2, 1), result["faces_b"])

    def test_surface_and_contact_cards_reference_valid_c3d10_faces(self):
        graph = contacts.ContactGraph(parts=["A", "B"], pairs=[
            contacts.ContactPair(a="A", b="B", type="contact", confidence=1.0)])
        resolved = contacts.resolve(fake_doc("A", "B"), graph, self.meshes,
                                    overrides=[{"a": "A", "b": "B", "friction": 0.35}])
        self.assertEqual(len(resolved), 1)
        study = {"title": "tet10 contact",
                 "materials": {"M": {"name": "M", "E": 1000.0, "nu": 0.3,
                                     "density": 1e-9}},
                 "part_materials": {"A": "M", "B": "M"},
                 "steps": [{"loads": [], "boundaries": []}]}
        text = contacts.inject_contacts(deck.build(study, mesh=self.mesh), resolved)
        lines = text.splitlines()
        self.assertIn("*ELEMENT, TYPE=C3D10", " ".join(lines).upper().replace("  ", " "))
        surface_rows = []
        for index, line in enumerate(lines):
            if line.upper().startswith("*SURFACE, NAME=CT_1_"):
                cursor = index + 1
                while cursor < len(lines) and not lines[cursor].startswith("*"):
                    surface_rows.append(lines[cursor])
                    cursor += 1
        self.assertTrue(surface_rows)
        for row in surface_rows:
            element_id, face = [item.strip() for item in row.split(",")]
            self.assertIn(int(element_id), self.mesh.elements)
            self.assertEqual(self.mesh.elements[int(element_id)].type, "C3D10")
            self.assertIn(face, ("S1", "S2", "S3", "S4"))
        cards = [line for line in lines if line.upper().startswith("*CONTACT PAIR")]
        self.assertEqual(len(cards), 1)
        self.assertLess(lines.index(cards[0]),
                        next(i for i, line in enumerate(lines) if line.startswith("*STEP")))
        self.assertIn("*FRICTION", lines)


class TestTargetsIncludeMidNodes(unittest.TestCase):
    """Load and fixed face targets resolve to nodes by geometry, so the
    mid-edge nodes of a C3D10 face are part of the set."""

    def setUp(self):
        self.mesh = single_tet10()

    def face_ids(self, number):
        element = self.mesh.elements[1]
        return sorted(element.nodes[i] for i in contacts.FACE_NODES["C3D10"][number - 1])

    def test_plane_targets_hold_all_six_face_nodes(self):
        # S1 lies in z = 0, S2 in y = 0, S4 in x = 0 for this tet.
        for number, axis in ((1, "z"), (2, "y"), (4, "x")):
            info = targets.resolve_target(
                self.mesh, {"part": "A", "kind": "face",
                            "plane": {"axis": axis, "value": 0.0}})
            self.assertEqual(info["nodes"], self.face_ids(number))
            self.assertEqual(info["count"], 6)
            mids = [n for n in info["nodes"] if n > 4]
            self.assertEqual(len(mids), 3)

    def test_load_and_fixed_cards_cover_the_mid_nodes(self):
        load = targets.resolve_target(self.mesh, {"part": "A", "kind": "face",
                                                  "plane": {"axis": "z", "value": 0.0}})
        fixed = targets.resolve_target(self.mesh, {"part": "A", "kind": "face",
                                                   "plane": {"axis": "x", "value": 0.0}})
        self.assertNotEqual(load["node_set"], fixed["node_set"])
        study = {"title": "tet10", "materials": {"M": {"name": "M", "E": 1000.0,
                                                       "nu": 0.3, "density": 1e-9}},
                 "part_materials": {"A": "M"},
                 "steps": [{"loads": [{"node_set": load["node_set"], "magnitude": 600.0,
                                       "direction": [0, 0, -1], "total": True}],
                            "boundaries": [{"node_set": fixed["node_set"],
                                            "dof": [1, 2, 3]}]}]}
        lines = deck.build(study, mesh=self.mesh).splitlines()
        start = lines.index("*CLOAD") + 1
        cload = []
        while not lines[start].startswith("*"):
            cload.append([item.strip() for item in lines[start].split(",")])
            start += 1
        self.assertEqual(sorted(int(row[0]) for row in cload), self.face_ids(1))
        self.assertAlmostEqual(sum(float(row[2]) for row in cload), -600.0)
        start = lines.index("*BOUNDARY") + 1
        bound = set()
        while not lines[start].startswith("*"):
            bound.add(int(lines[start].split(",")[0]))
            start += 1
        self.assertEqual(sorted(bound), self.face_ids(4))
        # The reaction node set (the fixed set) is printed with its mid nodes.
        self.assertIn("*NODE PRINT, NSET=%s, TOTALS=YES" % fixed["node_set"], lines)
        self.assertEqual(self.mesh.node_sets[fixed["node_set"]], set(self.face_ids(4)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
