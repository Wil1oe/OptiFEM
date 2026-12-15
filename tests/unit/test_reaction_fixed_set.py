"""T-210 (G-062): the reaction sums RF over the fixed-BC sets, not every node."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, extract  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "optifem_worker_t210", ROOT / "Mod" / "OptiFEM" / "worker.py")
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


def synthetic():
    """10 nodes: 1-4 fixed (two sets), 7-10 loaded with -1000 N X, 5-6 free."""
    nodes = {nid: deck.Node(nid, float(nid), 0.0, 0.0) for nid in range(1, 11)}
    mesh = deck.Mesh(nodes, {1: deck.Element(1, "C3D8", tuple(range(1, 9)))})
    mesh.node_sets["FIX_A"] = {1, 2}
    mesh.node_sets["FIX_B"] = {3, 4}
    mesh.node_sets["LOAD"] = {7, 8, 9, 10}
    mesh.node_sets["NALL"] = set(nodes)
    reactions = {}
    for nid in (1, 2, 3, 4):
        reactions[nid] = [250.0, 0.5, -0.25]       # support reacts +1000 N X
    for nid in (7, 8, 9, 10):
        reactions[nid] = [-250.0, -0.5, 0.25]      # applied -1000 N X
    reactions[5] = [1e-4, -1e-4, 0.0]
    reactions[6] = [-1e-4, 1e-4, 0.0]
    boundaries = [{"node_set": "FIX_A", "dof": [1, 2, 3]},
                  {"node_set": "FIX_B", "dof": [1, 2, 3]}]
    return mesh, {"reactions": reactions}, boundaries


class TestReactionSet(unittest.TestCase):
    def test_all_nodes_cancel(self):
        _, frd, _ = synthetic()
        self.assertLess(abs(extract.reaction(frd, None)[0]), 1e-6)

    def test_fixed_union_equals_minus_applied_load(self):
        mesh, frd, boundaries = synthetic()
        nodeset = worker._reaction_nodeset(mesh, {}, boundaries)
        self.assertEqual(nodeset, {1, 2, 3, 4})
        force = extract.reaction(frd, nodeset)
        applied = -1000.0
        self.assertLess(abs(force[0] - (-applied)) / abs(applied), 1e-3)

    def test_explicit_reaction_set_wins(self):
        mesh, frd, boundaries = synthetic()
        nodeset = worker._reaction_nodeset(mesh, {"reaction_node_set": "FIX_A"}, boundaries)
        self.assertEqual(nodeset, {1, 2})
        self.assertAlmostEqual(extract.reaction(frd, nodeset)[0], 500.0)

    def test_no_boundaries_keeps_all_nodes(self):
        mesh, _, _ = synthetic()
        self.assertIsNone(worker._reaction_nodeset(mesh, {}, []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
