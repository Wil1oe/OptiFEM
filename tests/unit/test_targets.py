"""T-096: target -> node-set resolution (face/point/box)."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, targets  # noqa: E402


def mesh_with_plane(nodes_z0, nodes_z10, part="Pad"):
    mesh = deck.Mesh(nodes={}, elements={})
    nid = 0
    for z, count in ((0.0, nodes_z0), (10.0, nodes_z10)):
        for index in range(count):
            nid += 1
            mesh.nodes[nid] = deck.Node(nid, float(index), 0.0, z)
    mesh.node_sets[part] = set(mesh.nodes)
    return mesh


class TestPlane(unittest.TestCase):
    def test_c3d8_face_selects_four_nodes(self):
        mesh = mesh_with_plane(4, 4)
        found = targets.nodes_on_plane(mesh, "Pad", "z", 0.0)
        self.assertEqual(len(found), 4)
        self.assertTrue(all(mesh.nodes[nid].z == 0.0 for nid in found))

    def test_c3d10_midside_nodes_on_plane_are_included(self):
        mesh = mesh_with_plane(8, 8)   # 8 on z=0 (corners + mid-side)
        found = targets.nodes_on_plane(mesh, "Pad", "z", 0.0)
        self.assertEqual(len(found), 8)

    def test_resolve_target_is_deterministic_and_named(self):
        mesh = mesh_with_plane(4, 4)
        target = {"kind": "face", "part": "Pad", "plane": {"axis": "z", "value": 0.0}}
        first = targets.resolve_target(mesh, dict(target))
        self.assertEqual(first["count"], 4)
        self.assertEqual(first["node_set"], targets.set_name(target))
        second = targets.resolve_target(mesh, dict(target))
        self.assertEqual(first["node_set"], second["node_set"])

    def test_missing_part_is_actionable(self):
        mesh = mesh_with_plane(4, 4)
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh, {"kind": "face", "part": "Missing",
                                          "plane": {"axis": "z", "value": 0.0}})
        self.assertIn("no node set", str(caught.exception))
        self.assertIn("Pad", str(caught.exception))

    def test_face_without_plane_or_doc_is_actionable(self):
        mesh = mesh_with_plane(4, 4)
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh, {"kind": "face", "part": "Pad", "sub": "Face9"})
        self.assertIn("needs an open document", str(caught.exception))
        self.assertIn("Pad.Face9", str(caught.exception))

    def test_empty_plane_reports_candidates(self):
        mesh = mesh_with_plane(4, 4)
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh, {"kind": "face", "part": "Pad",
                                          "plane": {"axis": "z", "value": 5.0}})
        self.assertIn("matched no nodes", str(caught.exception))
        self.assertIn("candidate planes", str(caught.exception))


class TestPointAndBox(unittest.TestCase):
    def test_point_nearest(self):
        mesh = mesh_with_plane(4, 4)
        node, distance = targets.nearest_node(mesh, "Pad", (3.0, 0.0, 9.0))
        self.assertEqual(mesh.nodes[node].z, 10.0)
        self.assertAlmostEqual(distance, 1.0)

    def test_box_subset(self):
        mesh = mesh_with_plane(4, 4)
        nodes = targets.nodes_in_box(mesh, "Pad", {"x": [0.0, 1.0], "y": [0.0, 0.0],
                                                   "z": [0.0, 10.0]})
        self.assertEqual(len(nodes), 4)
        self.assertTrue(all(mesh.nodes[nid].x <= 1.0 for nid in nodes))

    def test_box_target_resolution(self):
        mesh = mesh_with_plane(4, 4)
        info = targets.resolve_target(mesh, {"kind": "box", "part": "Pad",
                                             "box": {"x": [0, 10], "y": [0, 0],
                                                     "z": [10, 10]}})
        self.assertEqual(info["count"], 4)
        self.assertEqual(info["kind"], "box")


if __name__ == "__main__":
    unittest.main(verbosity=2)
