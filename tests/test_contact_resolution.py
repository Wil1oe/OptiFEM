#!/usr/bin/env python3
"""S3 mesh proximity, resolution, and post-solve checks."""

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts  # noqa: E402
from OptiFEM.core.parts import PartRef  # noqa: E402
from tests.fixtures.contact_meshes import block  # noqa: E402


def make_doc(a="BlockA", b="BlockB", material_b="Steel"):
    def obj(name, material=""):
        shape = types.SimpleNamespace(Solids=[types.SimpleNamespace(Volume=8000.0)])
        return types.SimpleNamespace(Name=name, TypeId="Part::Feature", Shape=shape,
                                     material=material, OptiFEM_Material=material)
    return types.SimpleNamespace(Objects=[obj(a), obj(b, material_b)],
                                 getObject=lambda name: None)


class TestMeshProximity(unittest.TestCase):
    def setUp(self):
        self.mesh_a = block(z0=0.0)
        self.mesh_b = block(z0=20.0)

    def test_touching_blocks_pair_all_interface_nodes(self):
        result = contacts.mesh_proximity(self.mesh_a, self.mesh_b, 0.01)
        self.assertEqual(len(result["node_pairs"]), 9)
        self.assertEqual(result["min_distance"], 0.0)
        self.assertTrue(result["faces_a"])
        self.assertTrue(result["faces_b"])
        self.assertEqual(result["node_pairs"],
                         sorted(result["node_pairs"], key=lambda p: (p[0], p[1])))

    def test_gap_beyond_tolerance_has_no_pairs(self):
        mesh_b = block(z0=22.0)
        result = contacts.mesh_proximity(self.mesh_a, mesh_b, 0.5)
        self.assertEqual(result["node_pairs"], [])

    def test_renamed_and_split_mesh_resolves_identically(self):
        renamed = block(z0=20.0, id_offset=500)
        first = contacts.mesh_proximity(self.mesh_a, self.mesh_b, 0.01)
        second = contacts.mesh_proximity(self.mesh_a, renamed, 0.01)
        self.assertEqual(len(first["node_pairs"]), len(second["node_pairs"]))
        self.assertEqual(len(first["faces_a"]), len(second["faces_a"]))
        self.assertEqual(len(first["faces_b"]), len(second["faces_b"]))


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.doc = make_doc()
        self.meshes = {"BlockA": block(z0=0.0), "BlockB": block(z0=20.0)}
        self.graph = contacts.ContactGraph(
            parts=["BlockA", "BlockB"],
            pairs=[contacts.ContactPair(a="BlockA", b="BlockB", type="contact",
                                        confidence=0.99)])

    def test_resolve_maps_master_slave_and_friction(self):
        resolved = contacts.resolve(self.doc, self.graph, self.meshes,
                                    materials=[{"name": "Steel", "friction": 0.3}])
        self.assertEqual(len(resolved), 1)
        item = resolved[0]
        self.assertIn(item.master, ("BlockA", "BlockB"))
        self.assertNotEqual(item.master, item.slave)
        self.assertTrue(item.faces_master and item.faces_slave)
        self.assertAlmostEqual(item.friction, 0.3)

    def test_override_friction_wins(self):
        resolved = contacts.resolve(self.doc, self.graph, self.meshes,
                                    overrides=[{"a": "BlockA", "b": "BlockB",
                                                "friction": 0.12}])
        self.assertAlmostEqual(resolved[0].friction, 0.12)

    def test_wrong_face_override_is_rejected(self):
        self.graph.pairs[0].evidence = contacts.ContactEvidence(
            distance=0.0, face_a="Face1", face_b="Face2")
        with self.assertRaises(contacts.ContactResolveError):
            contacts.resolve(self.doc, self.graph, self.meshes,
                             overrides=[{"a": "BlockA", "b": "BlockB",
                                         "face_a": "Face99"}])

    def test_ignore_and_flagged_pairs_are_excluded(self):
        self.graph.pairs[0].type = "ignore"
        self.assertEqual(contacts.resolve(self.doc, self.graph, self.meshes), [])

    def test_missing_mesh_raises(self):
        with self.assertRaises(contacts.ContactResolveError):
            contacts.resolve(self.doc, self.graph, {"BlockA": self.meshes["BlockA"]})

    def test_empty_sets_raise(self):
        far = {"BlockA": block(z0=0.0), "BlockB": block(z0=40.0)}
        with self.assertRaises(contacts.ContactResolveError):
            contacts.resolve(self.doc, self.graph, far)


class TestCheckAfterSolve(unittest.TestCase):
    def base(self, **overrides):
        data = {"applied_load": 1000.0, "load_axis": 2,
                "reaction": [0.0, 0.0, -1000.0],
                "node_pairs": [(1, 101)], "element_size": 10.0,
                "coordinates": {1: (0, 0, 20), 101: (0, 0, 20)},
                "displacements": {1: (0, 0, 0.001), 101: (0, 0, 0.0)},
                "normal": [0, 0, 1]}
        data.update(overrides)
        return data

    def test_good_result_passes(self):
        checks = contacts.check_after_solve(self.base())
        self.assertTrue(checks["resultant_ok"])
        self.assertTrue(checks["penetration_ok"])
        self.assertTrue(checks["moment_ok"])
        self.assertTrue(checks["ok"])

    def test_wrong_master_slave_or_missing_pair_fails_resultant(self):
        checks = contacts.check_after_solve(self.base(reaction=[0.0, 0.0, 0.0],
                                                      node_pairs=[]))
        self.assertFalse(checks["resultant_ok"])
        self.assertFalse(checks["ok"])

    def test_excessive_penetration_fails(self):
        checks = contacts.check_after_solve(self.base(
            displacements={1: (0, 0, 0.2), 101: (0, 0, 0.0)}))
        self.assertFalse(checks["penetration_ok"])
        self.assertFalse(checks["ok"])

    def test_reaction_moment_mismatch_fails(self):
        checks = contacts.check_after_solve(self.base(
            reaction_moment=[0.0, 0.0, 500.0]))
        self.assertFalse(checks["moment_ok"])
        self.assertFalse(checks["ok"])


if __name__ == "__main__":
    unittest.main()
