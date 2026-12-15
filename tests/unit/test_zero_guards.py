"""T-138: P001 empty-target and S007 zero-result guards."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, extract

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "optifem_worker_t138", ROOT / "Mod" / "OptiFEM" / "worker.py")
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


FRD = """-4  DISP        4    1
-5  D1          1    2    1    0
-5  D2          1    2    2    0
-5  D3          1    2    3    0
-5  ALL         1    2    0    0
-1  1  0.100000  0.000000  0.000000
-1  9  0.000000  0.200000  0.000000
-3
-4  STRESS      6    1
-5  SXX         1    4    1    1
-5  SYY         1    4    2    2
-5  SZZ         1    4    3    3
-5  SXY         1    4    1    2
-5  SYZ         1    4    2    3
-5  SZX         1    4    3    1
-1  1  50.0000  0.000000  0.000000  0.000000  0.000000  0.000000
-1  9  0.000000  120.000  0.000000  0.000000  0.000000  0.000000
-3
"""


def two_part_mesh():
    nodes = {}
    for index in range(1, 9):
        nodes[index] = deck.Node(index, float(index), 0.0, 0.0)
    elements = {1: deck.Element(1, "C3D8", tuple(range(1, 9)))}
    mesh = deck.Mesh(nodes, elements)
    mesh.node_sets["Box1"] = set(nodes)
    mesh.element_sets["Box1"] = {1}
    return mesh


class TestZeroGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t138-"))
        self.mesh = two_part_mesh()
        self.load = {"name": "push", "type": "force", "magnitude": -100,
                     "target": {"kind": "box", "part": "Box1",
                                "box": {"x": [-11, 11], "y": [-11, 11], "z": [-0.5, 0.5]}},
                     "dof": 3}

    def test_multipart_frd_parses_nonzero(self):
        path = self.tmp / "job.frd"
        path.write_text(FRD, encoding="utf-8")
        frd = extract.parse_frd(path)
        self.assertAlmostEqual(worker._max_displacement(frd), 0.2, places=12)
        self.assertAlmostEqual(extract.max_stress(frd), 120.0, places=6)
        self.assertGreater(worker._max_displacement(frd), 0.0)

    def test_target_with_zero_nodes_is_p001(self):
        bad = dict(self.load)
        bad["target"] = {"kind": "box", "part": "Box1",
                         "box": {"x": [500, 501], "y": [500, 501], "z": [500, 501]}}
        with self.assertRaises(ValueError) as ctx:
            worker._resolve_steps(self.mesh, None, {"loads": [bad], "boundaries": []})
        message = str(ctx.exception)
        self.assertIn("P001", message)
        self.assertIn("push", message)
        self.assertEqual(worker._failure_code(ctx.exception), "P001")

    def test_fixed_target_with_zero_nodes_is_p001(self):
        fixed = {"name": "base", "type": "fixed", "dof": ["ux", "uy", "uz"],
                 "target": {"kind": "box", "part": "Box1",
                            "box": {"x": [900, 901], "y": [900, 901], "z": [900, 901]}}}
        with self.assertRaises(ValueError) as ctx:
            worker._resolve_steps(self.mesh, None, {"loads": [fixed], "boundaries": []})
        self.assertIn("P001", str(ctx.exception))
        self.assertIn("base", str(ctx.exception))

    def test_all_zero_result_on_loaded_model_is_s007(self):
        results = {"max_displacement_mm": 0.0, "max_stress_mpa": 0.0,
                   "reaction_force_N": [0.0, 0.0, 0.0]}
        self.assertTrue(worker._zero_result(results, {"loads": [self.load]}))
        self.assertEqual(worker._failure_code(RuntimeError("S007: zero result")), "S007")

    def test_nonzero_or_unloaded_results_pass(self):
        loaded = {"loads": [self.load]}
        self.assertFalse(worker._zero_result(
            {"max_displacement_mm": 0.001, "max_stress_mpa": 0.0,
             "reaction_force_N": [0.0, 0.0, 0.0]}, loaded))
        self.assertFalse(worker._zero_result(
            {"max_displacement_mm": 0.0, "max_stress_mpa": 0.0,
             "reaction_force_N": [0.0, 0.0, 0.0]}, {"loads": []}))
        self.assertFalse(worker._zero_result(
            {"max_displacement_mm": 0.0, "max_stress_mpa": 0.0,
             "reaction_force_N": [0.0, 0.0, 0.0]},
            {"loads": [{"type": "force", "magnitude": 0}]}))


if __name__ == "__main__":
    unittest.main()
