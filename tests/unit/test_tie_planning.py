"""T-243 (G-125, G-114, G-126): bonded (tie) interfaces planned for the whole
model, order-2 tie/pretension faces, and flat faces of any orientation.

Hermetic: synthetic box meshes, fake FreeCAD faces, no solver."""

import io
import math
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, deck, targets  # noqa: E402
from OptiFEM.core import mesh as mesh_mod  # noqa: E402

# Kuhn split of a hex (corner index bits: x=1, y=2, z=4) into six tets that
# share the 0-7 diagonal, so neighbouring hexes match face to face.
KUHN = ((0, 1, 3, 7), (0, 3, 2, 7), (0, 2, 6, 7),
        (0, 6, 4, 7), (0, 4, 5, 7), (0, 5, 1, 7))
TET10_EDGES = ((0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3))


def _signed_volume(p):
    a, b, c, d = p
    u = [b[i] - a[i] for i in range(3)]
    v = [c[i] - a[i] for i in range(3)]
    w = [d[i] - a[i] for i in range(3)]
    return (u[0] * (v[1] * w[2] - v[2] * w[1]) - u[1] * (v[0] * w[2] - v[2] * w[0])
            + u[2] * (v[0] * w[1] - v[1] * w[0]))


def add_box(mesh, part, low, high, divisions, etype="C3D4", transform=None):
    """Mesh the box low..high as `divisions` hexes per axis split into tets;
    nodes get fresh ids (each part has its own nodes, as in OptiFEM)."""
    node_id = max(mesh.nodes) if mesh.nodes else 0
    element_id = max(mesh.elements) if mesh.elements else 0
    nx, ny, nz = divisions
    grid = {}
    part_nodes, part_elements = set(), set()

    def place(point):
        return transform(point) if transform else point

    for i in range(nx + 1):
        for j in range(ny + 1):
            for k in range(nz + 1):
                node_id += 1
                point = place((low[0] + (high[0] - low[0]) * i / nx,
                               low[1] + (high[1] - low[1]) * j / ny,
                               low[2] + (high[2] - low[2]) * k / nz))
                mesh.nodes[node_id] = deck.Node(node_id, *point)
                grid[(i, j, k)] = node_id
                part_nodes.add(node_id)
    mids = {}
    for i in range(nx):
        for j in range(ny):
            for k in range(nz):
                corner = [grid[(i + (b & 1), j + ((b >> 1) & 1), k + ((b >> 2) & 1))]
                          for b in range(8)]
                for tet in KUHN:
                    ids = [corner[t] for t in tet]
                    pts = [(mesh.nodes[n].x, mesh.nodes[n].y, mesh.nodes[n].z) for n in ids]
                    if _signed_volume(pts) < 0:
                        ids[1], ids[2] = ids[2], ids[1]
                    if etype == "C3D10":
                        extra = []
                        for a, b in TET10_EDGES:
                            key = frozenset((ids[a], ids[b]))
                            if key not in mids:
                                node_id += 1
                                pa, pb = mesh.nodes[ids[a]], mesh.nodes[ids[b]]
                                mesh.nodes[node_id] = deck.Node(
                                    node_id, (pa.x + pb.x) / 2, (pa.y + pb.y) / 2,
                                    (pa.z + pb.z) / 2)
                                mids[key] = node_id
                                part_nodes.add(node_id)
                            extra.append(mids[key])
                        ids = ids + extra
                    element_id += 1
                    mesh.elements[element_id] = deck.Element(element_id, etype, tuple(ids))
                    part_elements.add(element_id)
    mesh.add_node_set(part, part_nodes)
    mesh.add_element_set(part, part_elements)
    return mesh


def part_mesh(mesh, part):
    return deck.Mesh(nodes={n: mesh.nodes[n] for n in mesh.node_sets[part]},
                     elements={e: mesh.elements[e] for e in mesh.element_sets[part]})


def fake_doc(names):
    def obj(name):
        shape = types.SimpleNamespace(Solids=[types.SimpleNamespace(Volume=1.0)])
        return types.SimpleNamespace(Name=name, TypeId="Part::Feature", Shape=shape,
                                     material="", OptiFEM_Material="")
    return types.SimpleNamespace(Objects=[obj(name) for name in names],
                                 getObject=lambda name: None)


def resolve_ties(mesh, pairs):
    names = sorted({name for pair in pairs for name in pair})
    graph = contacts.ContactGraph(parts=names, pairs=[
        contacts.ContactPair(a=a, b=b, type="tie", confidence=1.0) for a, b in pairs])
    meshes = {name: part_mesh(mesh, name) for name in names}
    return contacts.resolve(fake_doc(names), graph, meshes)


def build_deck(mesh, moduli, boundaries=(), loads=()):
    materials = {"M%d" % i: {"name": "M%d" % i, "E": e, "nu": 0.3, "density": 1e-9}
                 for i, e in enumerate(sorted(set(moduli.values())))}
    by_e = {m["E"]: name for name, m in materials.items()}
    study = {"title": "ties", "materials": materials,
             "part_materials": {part: by_e[e] for part, e in moduli.items()},
             "steps": [{"loads": list(loads), "boundaries": list(boundaries)}]}
    return deck.build(study, mesh=mesh)


def side_x_fixed(mesh, part, x=0.0):
    return {nid for nid in mesh.node_sets[part] if abs(mesh.nodes[nid].x - x) < 1e-9}


class TieSelectionMixin:
    def assert_clean(self, text):
        report = contacts.tie_dependency_report(text)
        self.assertEqual(report["multi_slave"], [])
        self.assertEqual(report["slave_also_master"], [])
        self.assertEqual(report["slave_fixed"], [])
        self.assertGreater(report["slave_nodes"], 0)
        return report


class TestTieInterface(unittest.TestCase):
    def test_only_shared_surface_nodes_are_candidates(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (2, 2, 1), (4, 4, 2))
        add_box(mesh, "B", (0, 0, 1), (2, 2, 2), (2, 2, 2))
        resolved = resolve_ties(mesh, [("A", "B")])
        tie = resolved[0].tie
        for side, z in (("a", 1.0), ("b", 1.0)):
            nodes = tie[side]["nodes"]
            self.assertTrue(nodes)
            self.assertTrue(all(abs(mesh.nodes[n].z - z) < 1e-9 for n in nodes))
        # 5 x 5 grid on A's top, 3 x 3 on B's bottom; nothing from the sides.
        self.assertEqual(len(tie["a"]["nodes"]), 25)
        self.assertEqual(len(tie["b"]["nodes"]), 9)
        self.assertLess(tie["tolerance"], 0.2)

    def test_finer_side_is_the_slave(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (2, 2, 1), (2, 2, 1))
        add_box(mesh, "B", (0, 0, 1), (2, 2, 2), (4, 4, 2))
        resolved = resolve_ties(mesh, [("A", "B")])
        contacts.plan_ties(resolved, log=io.StringIO())
        self.assertEqual(resolved[0].slave, "B")
        self.assertEqual(resolved[0].tie_log["reason"], "finer mesh")

    def test_equal_mesh_takes_the_softer_side(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (1, 1, 1), (2, 2, 2))
        add_box(mesh, "B", (0, 0, 1), (1, 1, 2), (2, 2, 2))
        resolved = resolve_ties(mesh, [("A", "B")])
        contacts.plan_ties(resolved, moduli={"A": 70000.0, "B": 12000.0},
                           log=io.StringIO())
        self.assertEqual(resolved[0].slave, "B")
        self.assertEqual(resolved[0].tie_log["reason"], "softer")


class TestGlobalSlaveChoice(TieSelectionMixin, unittest.TestCase):
    def test_chain_of_three_blocks_shared_node_on_two_interfaces(self):
        # B and C side by side, A bridging both: nodes on the line x = 1,
        # z = 1 lie on the A-B, A-C and B-C interfaces at once.
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 1), (2, 1, 2), (4, 2, 2))
        add_box(mesh, "B", (0, 0, 0), (1, 1, 1), (2, 2, 2))
        add_box(mesh, "C", (1, 0, 0), (2, 1, 1), (2, 2, 2))
        resolved = resolve_ties(mesh, [("A", "B"), ("A", "C"), ("B", "C")])
        candidates = {}
        for item in resolved:
            for side in ("a", "b"):
                for nid in item.tie[side]["nodes"]:
                    candidates.setdefault(nid, []).append(item)
        shared = [n for n, items in candidates.items() if len(items) > 1]
        self.assertTrue(shared, "the synthetic model must have shared nodes")
        log = io.StringIO()
        summary = contacts.plan_ties(resolved, moduli={"A": 1.0, "B": 2.0, "C": 3.0},
                                     log=log)
        seen = set()
        masters = set()
        for item in resolved:
            side = "a" if item.slave == item.a else "b"
            other = "b" if side == "a" else "a"
            masters.update(item.tie[other]["face_nodes"])
            self.assertFalse(seen & set(item.slave_nodes))
            seen.update(item.slave_nodes)
        self.assertFalse(seen & masters)
        self.assertEqual(summary["ties"], 3)
        lines = log.getvalue().splitlines()
        self.assertEqual(len(lines), 4)          # one per tie + summary
        self.assertTrue(all(line.startswith("contacts: tie CT_") for line in lines[:3]))
        self.assertIn("dropped", lines[0])
        text = contacts.inject_contacts(build_deck(mesh, {"A": 1.0, "B": 2.0, "C": 3.0}),
                                        resolved, log=io.StringIO())
        self.assert_clean(text)
        self.assertEqual(sum(1 for l in text.splitlines() if l.startswith("*TIE")), 3)

    def test_t_junction(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "Bar", (0, 0, 0), (3, 1, 1), (6, 2, 2))
        add_box(mesh, "Stem", (1, 0, 1), (2, 1, 3), (2, 2, 4))
        add_box(mesh, "Side", (2, 0, 1), (3, 1, 2), (3, 3, 3))
        resolved = resolve_ties(mesh, [("Bar", "Stem"), ("Bar", "Side"), ("Side", "Stem")])
        moduli = {"Bar": 5.0, "Stem": 5.0, "Side": 5.0}
        text = contacts.inject_contacts(build_deck(mesh, moduli), resolved,
                                        log=io.StringIO())
        report = self.assert_clean(text)
        self.assertEqual(report["ties"], 3)
        dropped = sum(sum(item.tie_log["dropped"].values()) for item in resolved)
        self.assertGreater(dropped, 0)

    def test_slave_on_a_fixed_face_is_dropped(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (2, 1, 1), (4, 2, 2))   # finer: slave
        add_box(mesh, "B", (0, 0, 1), (2, 1, 2), (2, 1, 1))
        fixed = side_x_fixed(mesh, "A")
        mesh.node_sets["FIX"] = fixed
        resolved = resolve_ties(mesh, [("A", "B")])
        text = contacts.inject_contacts(
            build_deck(mesh, {"A": 1.0, "B": 2.0},
                       boundaries=[{"node_set": "FIX", "dof": [1, 2, 3]}]),
            resolved, log=io.StringIO())
        self.assert_clean(text)
        item = resolved[0]
        self.assertEqual(item.slave, "A")
        self.assertEqual(item.tie_log["dropped"]["fixed"], 3)   # x = 0 edge, 3 nodes
        self.assertFalse(set(item.slave_nodes) & fixed)

    def test_tie_that_loses_all_slaves_is_refused(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (1, 1, 1), (2, 2, 2))
        add_box(mesh, "B", (0, 0, 1), (1, 1, 2), (1, 1, 1))
        resolved = resolve_ties(mesh, [("A", "B")])
        everything = set(mesh.node_sets["A"]) | set(mesh.node_sets["B"])
        with self.assertRaises(contacts.ContactResolveError) as caught:
            contacts.plan_ties(resolved, fixed_nodes=everything, log=io.StringIO())
        message = str(caught.exception)
        self.assertIn("lost all", message)
        self.assertIn("A / B", message)
        self.assertIn("fixed by a boundary condition", message)

    def test_no_node_dependent_twice_in_a_parsed_deck(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 1), (2, 1, 2), (4, 2, 2))
        add_box(mesh, "B", (0, 0, 0), (1, 1, 1), (3, 3, 3))
        add_box(mesh, "C", (1, 0, 0), (2, 1, 1), (3, 3, 3))
        resolved = resolve_ties(mesh, [("A", "B"), ("A", "C"), ("B", "C")])
        text = contacts.inject_contacts(build_deck(mesh, {"A": 1.0, "B": 1.0, "C": 1.0}),
                                        resolved, log=io.StringIO())
        # Parse the slave NSETs back and count memberships ourselves.
        lines = text.splitlines()
        counts = {}
        for index, line in enumerate(lines):
            if line.startswith("*NSET, NSET=CT_") and line.endswith("_SLAVE_N"):
                cursor = index + 1
                while not lines[cursor].startswith("*"):
                    for item in lines[cursor].split(","):
                        counts[int(item)] = counts.get(int(item), 0) + 1
                    cursor += 1
        self.assertTrue(counts)
        self.assertEqual(max(counts.values()), 1)
        self.assert_clean(text)
        for index, line in enumerate(lines):
            if line.startswith("*TIE"):
                self.assertIn("POSITION TOLERANCE=", line)
                self.assertTrue(line.endswith(", ADJUST=NO"))
                slave, master = [s.strip() for s in lines[index + 1].split(",")]
                self.assertTrue(slave.endswith("_SLAVE") and master.endswith("_MASTER"))
        self.assertTrue(any(line.startswith("*SURFACE, NAME=CT_1_SLAVE, TYPE=NODE")
                            for line in lines))

    def test_old_style_per_pair_ties_would_conflict(self):
        """Control: the same model with every interface node a slave of every
        tie it touches has doubly dependent nodes (what G-125 fixed)."""
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 1), (2, 1, 2), (4, 2, 2))
        add_box(mesh, "B", (0, 0, 0), (1, 1, 1), (2, 2, 2))
        add_box(mesh, "C", (1, 0, 0), (2, 1, 1), (2, 2, 2))
        resolved = resolve_ties(mesh, [("A", "B"), ("A", "C")])
        a_nodes = [set(item.tie["a"]["nodes"]) for item in resolved]
        self.assertTrue(a_nodes[0] & a_nodes[1])


class TestOrderTwo(TieSelectionMixin, unittest.TestCase):
    def test_c3d10_tie_uses_six_node_faces(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (2, 1, 1), (4, 2, 2), etype="C3D10")
        add_box(mesh, "B", (0, 0, 1), (2, 1, 2), (2, 1, 1), etype="C3D10")
        mesh_mod.check_quality(mesh)
        resolved = resolve_ties(mesh, [("A", "B")])
        text = contacts.inject_contacts(build_deck(mesh, {"A": 1.0, "B": 2.0}),
                                        resolved, log=io.StringIO())
        self.assert_clean(text)
        item = resolved[0]
        # A's top: 9 x 5 nodes with mid-edge nodes (4 x 2 hexes, order 2)
        self.assertEqual(item.slave, "A")
        self.assertEqual(len(item.slave_nodes), 9 * 5)
        for element_id, face in item.faces_master:
            self.assertEqual(mesh.elements[element_id].type, "C3D10")
            self.assertIn(face, (1, 2, 3, 4))
            nodes = [item for item in mesh.elements[element_id].nodes]
            row = contacts.FACE_NODES["C3D10"][face - 1]
            self.assertEqual(len(row), 6)
            self.assertTrue(all(abs(mesh.nodes[nodes[i]].z - 1.0) < 1e-9 for i in row))

    def test_surface_faces_c3d10_numbering_matches_c3d4(self):
        for etype in ("C3D4", "C3D10"):
            mesh = deck.Mesh(nodes={}, elements={})
            add_box(mesh, "P", (0, 0, 0), (1, 1, 1), (2, 2, 2), etype=etype)
            faces = mesh_mod.surface_faces(mesh, mesh.element_sets["P"], "z", 1.0, 1e-9)
            self.assertEqual(len(faces), 8)        # 2 x 2 hexes, 2 triangles each
            table = mesh_mod.TET10_FACES if etype == "C3D10" else mesh_mod.TET_FACES
            for element_id, face in faces:
                element = mesh.elements[element_id]
                ids = [element.nodes[i] for i in table[face]]
                self.assertTrue(all(abs(mesh.nodes[n].z - 1.0) < 1e-9 for n in ids))
                if etype == "C3D10":
                    self.assertEqual(
                        frozenset(ids),
                        frozenset(element.nodes[i]
                                  for i in contacts.FACE_NODES["C3D10"][face - 1]))
            if etype == "C3D4":
                c3d4 = sorted(faces)
            else:
                self.assertEqual(sorted(faces), c3d4)

    def test_surface_faces_still_refuses_other_types(self):
        mesh = deck.Mesh(nodes={i: deck.Node(i, 0.0, 0.0, 0.0) for i in range(1, 9)},
                         elements={1: deck.Element(1, "C3D8", tuple(range(1, 9)))})
        with self.assertRaises(mesh_mod.MeshError) as caught:
            mesh_mod.surface_faces(mesh, {1}, "z", 0.0)
        self.assertIn("C3D4 and C3D10", str(caught.exception))


class TestFrictionalContactUnchanged(unittest.TestCase):
    """Frictional contact cards (the bamboo test joint path) are byte-equal
    to the cards before T-243."""

    def test_contact_cards_are_unchanged(self):
        item = contacts.ResolvedContact(
            a="Body", b="Body001", type="contact", master="Body001", slave="Body",
            faces_master=[(7, 2), (9, 4)], faces_slave=[(1, 1)], friction=0.35,
            node_pairs=[(1, 2, 0.0)])
        expected = ["*SURFACE, NAME=CT_1_MASTER, TYPE=ELEMENT", "7, S2", "9, S4",
                    "*SURFACE, NAME=CT_1_SLAVE, TYPE=ELEMENT", "1, S1",
                    "*CONTACT PAIR, INTERACTION=CT_1_INT, TYPE=SURFACE TO SURFACE",
                    "CT_1_SLAVE, CT_1_MASTER",
                    "*SURFACE INTERACTION, NAME=CT_1_INT",
                    "*SURFACE BEHAVIOR, PRESSURE-OVERCLOSURE=LINEAR", "50.0",
                    "*FRICTION", "0.35"]
        self.assertEqual(contacts.contact_cards([item]), expected)
        deck_text = "*NODE\n1, 0, 0, 0\n*STEP\n*BOUNDARY\n1, 1, 1, 0\n*END STEP\n"
        self.assertEqual(contacts.inject_contacts(deck_text, [item]),
                         "*NODE\n1, 0, 0, 0\n" + "\n".join(expected) +
                         "\n*STEP\n*BOUNDARY\n1, 1, 1, 0\n*END STEP\n")

    def test_contact_pairs_still_use_the_proximity_window(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "A", (0, 0, 0), (1, 1, 1), (2, 2, 2))
        add_box(mesh, "B", (0, 0, 1), (1, 1, 2), (2, 2, 2))
        graph = contacts.ContactGraph(parts=["A", "B"], pairs=[
            contacts.ContactPair(a="A", b="B", type="contact", confidence=1.0)])
        resolved = contacts.resolve(fake_doc(["A", "B"]), graph,
                                    {"A": part_mesh(mesh, "A"), "B": part_mesh(mesh, "B")})
        self.assertIsNone(resolved[0].tie)
        self.assertTrue(resolved[0].node_pairs)


# --------------------------------------------------------------------------
# G-126: flat faces of any orientation
# --------------------------------------------------------------------------

class Vec:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class FakeWire:
    def __init__(self, points):
        self.points = points

    def discretize(self, *args, **kwargs):
        return [Vec(*p) for p in self.points]


class FakePlaneSurface:
    TypeId = "Part::GeomPlane"

    def __init__(self, axis):
        self.Axis = Vec(*axis)


class FakeFlatFace:
    ShapeType = "Face"

    def __init__(self, centre, axis, loops):
        self.Surface = FakePlaneSurface(axis)
        self.CenterOfMass = Vec(*centre)
        self.Wires = [FakeWire(loop) for loop in loops]


def rotation_x(angle_deg):
    c, s = math.cos(math.radians(angle_deg)), math.sin(math.radians(angle_deg))
    return lambda p: (p[0], c * p[1] - s * p[2], s * p[1] + c * p[2])


def doc_with(part, face):
    shape = types.SimpleNamespace(getElement=lambda sub: face)
    return types.SimpleNamespace(getObject=lambda name: types.SimpleNamespace(Shape=shape))


class TestTiltedFlatFace(unittest.TestCase):
    def setUp(self):
        # A 4 x 2 x 1 block rotated 25 deg about x; its top face (z = 1 before
        # rotation) is tilted. A second block of the SAME part lies beside it
        # on the same plane, outside the top face's outline.
        self.rotate = rotation_x(25.0)
        self.mesh = deck.Mesh(nodes={}, elements={})
        add_box(self.mesh, "P", (0, 0, 0), (4, 2, 1), (4, 2, 2), transform=self.rotate)
        add_box(self.mesh, "Q", (5, 0, 0), (7, 2, 1), (2, 2, 2), transform=self.rotate)
        self.mesh.node_sets["P"] |= self.mesh.node_sets.pop("Q")
        self.mesh.element_sets["P"] |= self.mesh.element_sets.pop("Q")
        outline = [self.rotate(p) for p in ((0, 0, 1), (4, 0, 1), (4, 2, 1), (0, 2, 1))]
        normal = self.rotate((0.0, 0.0, 1.0))
        self.face = FakeFlatFace(self.rotate((2.0, 1.0, 1.0)), normal, [outline])

    def top_nodes(self, x_max):
        result = []
        for nid in self.mesh.node_sets["P"]:
            node = self.mesh.nodes[nid]
            # undo the rotation
            c, s = math.cos(math.radians(-25)), math.sin(math.radians(-25))
            z = s * node.y + c * node.z
            if abs(z - 1.0) < 1e-9 and node.x <= x_max + 1e-9:
                result.append(nid)
        return sorted(result)

    def test_tilted_face_resolves_to_its_own_nodes_only(self):
        info = targets.resolve_target(
            self.mesh, {"kind": "face", "part": "P", "sub": "Face6"},
            doc_with("P", self.face))
        expected = self.top_nodes(4.0)
        self.assertEqual(info["nodes"], expected)
        self.assertEqual(info["count"], 5 * 3)       # 4 x 2 divisions
        on_plane = self.top_nodes(99.0)
        self.assertGreater(len(on_plane), len(expected))   # Q's top is excluded
        self.assertEqual(info["detail"]["surface"], "Plane")
        self.assertNotIn("axis", info["detail"])
        self.assertAlmostEqual(info["detail"]["normal"][2], math.cos(math.radians(25)))

    def test_old_axis_plane_found_almost_nothing(self):
        # What G-126 was: the dominant-axis plane through the centre.
        centre = self.face.CenterOfMass
        found = targets.nodes_on_plane(self.mesh, "P", "z", centre.z, 1e-4)
        self.assertNotEqual(found, self.top_nodes(4.0))
        self.assertLess(len(set(found) & set(self.top_nodes(4.0))), 15)

    def test_hole_in_the_outline_is_excluded(self):
        mesh = deck.Mesh(nodes={}, elements={})
        add_box(mesh, "R", (0, 0, 0), (4, 4, 1), (4, 4, 1))
        outer = [(0, 0, 1), (4, 0, 1), (4, 4, 1), (0, 4, 1)]
        hole = [(1.5, 1.5, 1), (2.5, 1.5, 1), (2.5, 2.5, 1), (1.5, 2.5, 1)]
        face = FakeFlatFace((2.0, 2.0, 1.0), (0, 0, 1), [outer, hole])
        info = targets.resolve_target(mesh, {"kind": "face", "part": "R", "sub": "Face1"},
                                      doc_with("R", face))
        self.assertEqual(info["count"], 25 - 1)       # node (2, 2) is in the hole
        self.assertEqual(info["detail"]["axis"], "z")
        self.assertAlmostEqual(info["detail"]["value"], 1.0)

    def test_tolerance_is_mesh_relative(self):
        info = targets.resolve_target(
            self.mesh, {"kind": "face", "part": "P", "sub": "Face6"},
            doc_with("P", self.face))
        edge = info["detail"]["edge_mm"]
        self.assertGreater(edge, 0.4)
        self.assertAlmostEqual(info["detail"]["outline_tolerance"],
                               targets.OUTLINE_TOL_FACTOR * edge)

    def test_face_without_wires_falls_back_to_the_plane(self):
        face = FakeFlatFace(self.face.CenterOfMass.__dict__.values(), (0, 0, 1), [])
        face.CenterOfMass = self.face.CenterOfMass
        face.Surface = self.face.Surface
        info = targets.resolve_target(
            self.mesh, {"kind": "face", "part": "P", "sub": "Face6"}, doc_with("P", face))
        self.assertEqual(info["count"], len(self.top_nodes(99.0)))
        self.assertEqual(info["detail"]["outline_loops"], 0)


class TestCurvedFaceUnchanged(unittest.TestCase):
    def test_cylinder_path_is_unchanged(self):
        mesh = deck.Mesh(nodes={}, elements={})
        for index in range(12):
            angle = 2 * math.pi * index / 12
            mesh.nodes[index + 1] = deck.Node(index + 1, 5 * math.cos(angle),
                                              5 * math.sin(angle), float(index % 3))
        mesh.nodes[99] = deck.Node(99, 0.0, 0.0, 1.0)
        mesh.node_sets["C"] = set(mesh.nodes)
        surface = types.SimpleNamespace(TypeId="Part::GeomCylinder", Radius=5.0,
                                        Center=Vec(0, 0, 0), Axis=Vec(0, 0, 1))
        face = types.SimpleNamespace(ShapeType="Face", Surface=surface,
                                     BoundBox=types.SimpleNamespace(
                                         XMin=-5, XMax=5, YMin=-5, YMax=5, ZMin=0, ZMax=2))
        info = targets.resolve_target(mesh, {"kind": "face", "part": "C", "sub": "Face1"},
                                      doc_with("C", face))
        self.assertEqual(info["count"], 12)
        self.assertEqual(info["detail"]["surface"], "Cylinder")
        self.assertEqual(info["nodes"],
                         targets.nodes_on_cylinder(mesh, "C", (0, 0, 0), (0, 0, 1), 5.0,
                                                   0.0, 2.0, 1e-4))


if __name__ == "__main__":
    unittest.main()


class TestTieSolverThreads(unittest.TestCase):
    """T-243: decks with *TIE run the equation solver single-threaded."""

    def write(self, text):
        import tempfile
        handle = tempfile.NamedTemporaryFile("w", suffix=".inp", delete=False)
        handle.write(text)
        handle.close()
        self.addCleanup(lambda: Path(handle.name).unlink())
        return handle.name

    def test_tie_deck_pins_the_equation_solver(self):
        from OptiFEM.core import solve
        inp = self.write("*NODE\n1,0,0,0\n*TIE, NAME=CT_1, POSITION TOLERANCE=1\nS, M\n*STEP\n")
        env, note = solve.solver_env(inp, 10, base={})
        self.assertEqual(env["CCX_NPROC_EQUATION_SOLVER"], "1")
        self.assertEqual(env["CCX_NPROC_STIFFNESS"], "10")
        self.assertEqual(env["CCX_NPROC_RESULTS"], "10")
        self.assertIn("*TIE", note)

    def test_contact_deck_keeps_all_threads(self):
        from OptiFEM.core import solve
        inp = self.write("*NODE\n1,0,0,0\n*CONTACT PAIR, INTERACTION=I\nS, M\n"
                         "** *TIE in a comment does not count\n*STEP\n")
        env, note = solve.solver_env(inp, 10, base={})
        self.assertEqual(env, solve.ccx_env(10, base={}))
        self.assertEqual(note, "")

    def test_single_thread_needs_no_note(self):
        from OptiFEM.core import solve
        inp = self.write("*TIE, NAME=T\nS, M\n")
        env, note = solve.solver_env(inp, 1, base={})
        self.assertEqual(env["CCX_NPROC_EQUATION_SOLVER"], "1")
        self.assertEqual(note, "")


def fake_tie(a, b, side_a, side_b):
    """A ResolvedContact with a synthetic interface: side = (edge, candidate
    nodes, face nodes)."""
    def side(edge, nodes, face_nodes):
        return {"faces": [(n, 1) for n in sorted(face_nodes)], "nodes": sorted(nodes),
                "face_nodes": sorted(face_nodes), "edge": edge}
    return contacts.ResolvedContact(
        a=a, b=b, type="tie", master=b, slave=a, faces_master=[], faces_slave=[],
        friction=None, node_pairs=[],
        tie={"a": side(*side_a), "b": side(*side_b), "tolerance": 0.1,
             "position_tolerance": 0.2, "typical_edge": 1.0})


class TestTieRoleSwap(unittest.TestCase):
    """T-244 (G-131): a tie whose slaves all sit on another tie's master
    surface swaps roles instead of failing the sample."""

    def test_swap_when_slaves_lie_on_another_master_surface(self):
        # Y: S/P, P finer -> P slave, S master (S nodes 1-4).
        # X: S/B, S finer -> S slave, but S's candidates 3, 4 are Y's master.
        y = fake_tie("P", "S", (0.5, {101, 102}, {101, 102}), (1.0, {1, 2, 3, 4}, {1, 2, 3, 4}))
        x = fake_tie("B", "S", (2.0, {201, 202}, {201, 202}), (1.0, {3, 4}, {3, 4, 5}))
        log = io.StringIO()
        summary = contacts.plan_ties([y, x], log=log)
        self.assertEqual(x.slave, "B")
        self.assertEqual(x.master, "S")
        self.assertTrue(x.tie_log["swapped"])
        self.assertTrue(x.tie_log["reason"].startswith("swapped"))
        self.assertEqual(sorted(x.slave_nodes), [201, 202])
        self.assertEqual(y.slave, "P")
        self.assertFalse(y.tie_log["swapped"])
        self.assertEqual(summary["swapped"], ["CT_2"])
        self.assertIn("roles swapped: CT_2", log.getvalue())
        all_slaves = list(x.slave_nodes) + list(y.slave_nodes)
        self.assertEqual(len(all_slaves), len(set(all_slaves)))
        cards = "\n".join(contacts.contact_cards([y, x]))
        self.assertIn("CT_2_SLAVE, CT_2_MASTER", cards)

    def test_blocking_tie_is_swapped_when_both_orientations_fail(self):
        # X = S/B: S side blocked by Y's master (S), B side blocked by Z's
        # master (B). Swapping Z (B becomes Z's slave on node 203 only)
        # frees node 201 for X.
        y = fake_tie("P", "S", (0.5, {101, 102}, {101, 102}), (1.0, {1, 2, 3, 4}, {1, 2, 3, 4}))
        x = fake_tie("B", "S", (2.0, {201}, {201}), (1.0, {3, 4}, {3, 4}))
        z = fake_tie("B", "Q", (2.0, {203}, {201, 203}), (0.5, {301}, {301}))
        summary = contacts.plan_ties([y, x, z], log=io.StringIO())
        self.assertEqual(x.slave, "B")
        self.assertEqual(x.slave_nodes, [201])
        self.assertEqual(z.slave, "B")
        self.assertEqual(z.slave_nodes, [203])
        self.assertIn("frees slave nodes for CT_2", z.tie_log["reason"])
        self.assertEqual(summary["swapped"], ["CT_2", "CT_3"])
        masters = set()
        for item in (x, y, z):
            side = "a" if item.slave == item.a else "b"
            masters.update(item.tie["b" if side == "a" else "a"]["face_nodes"])
        slaves = [n for item in (x, y, z) for n in item.slave_nodes]
        self.assertEqual(len(slaves), len(set(slaves)))
        self.assertFalse(set(slaves) & masters)

    def test_refused_only_when_no_orientation_connects_the_pair(self):
        x = fake_tie("A", "B", (1.0, {1, 2}, {1, 2}), (2.0, {11, 12}, {11, 12}))
        with self.assertRaises(contacts.ContactResolveError) as caught:
            contacts.plan_ties([x], fixed_nodes={1, 2, 11, 12}, log=io.StringIO())
        message = str(caught.exception)
        self.assertIn("tie CT_1 (A / B) cannot be connected", message)
        self.assertIn("slave A lost all 2 node(s)", message)
        self.assertIn("slave B lost all 2 node(s)", message)
        self.assertIn("swapping its master/slave roles", message)

    def test_no_swap_when_the_plan_already_works(self):
        y = fake_tie("P", "S", (0.5, {101}, {101}), (1.0, {1}, {1}))
        summary = contacts.plan_ties([y], log=io.StringIO())
        self.assertEqual(summary["swapped"], [])
        self.assertFalse(y.tie_log["swapped"])
