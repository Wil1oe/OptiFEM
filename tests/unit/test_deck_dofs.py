"""T-139: CLOAD DOF follows the direction vector; fixed DOFs keep all three."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck


def mesh_with(nodes):
    values = {nid: deck.Node(nid, float(nid), 0.0, 0.0) for nid in nodes}
    elements = {1: deck.Element(1, "C3D8", tuple(nodes[:8]))}
    mesh = deck.Mesh(values, elements)
    mesh.node_sets["SET"] = set(nodes)
    return mesh


class TestDeckDofs(unittest.TestCase):
    def emit(self, step, nodes=(1, 2, 3, 4, 5, 6, 7, 8)):
        mesh = mesh_with(list(nodes))
        lines = []
        deck._write_step(lines, mesh, step, {}, [], None)
        return lines

    @staticmethod
    def cards(lines, node=None):
        """Data lines only (a line starts with a node id, not a keyword)."""
        out = []
        for line in lines:
            first = line.split(",")[0].strip()
            if not first.isdigit():
                continue
            if node is not None and first != str(node):
                continue
            out.append(line)
        return out

    # G-064 (T-210 operator decision): force = magnitude x unit(direction).
    # This replaces the T-148/G-031 rule where a single-axis direction only
    # selected the DOF and the magnitude carried the sign.

    def test_minus_x_direction_with_positive_magnitude_is_minus_x(self):
        lines = self.emit({"loads": [{"node_set": "SET", "direction": [-1, 0, 0],
                                      "magnitude": 1000, "dof": 3, "total": True}]})
        cload = [line for line in self.cards(lines) if line.split(",")[1].strip() == "1"]
        self.assertEqual(len(cload), 8)
        self.assertTrue(all(line.endswith("-125") for line in cload))
        self.assertAlmostEqual(sum(float(line.split(",")[2]) for line in cload), -1000.0)
        self.assertEqual([line for line in self.cards(lines)
                          if line.split(",")[1].strip() == "3"], [])

    def test_minus_x_direction_with_negative_magnitude_is_plus_x(self):
        # Was -12.5 under T-148; the set direction now flips the sign.
        lines = self.emit({"loads": [{"node_set": "SET", "direction": [-1, 0, 0],
                                      "magnitude": -100, "total": True}]})
        cload = [line for line in self.cards(lines) if line.split(",")[1].strip() == "1"]
        self.assertEqual(len(cload), 8)
        self.assertTrue(all(line.endswith(" 12.5") for line in cload))

    def test_negative_magnitude_with_plus_x_is_minus_x(self):
        lines = self.emit({"loads": [{"node_set": "SET", "direction": [1, 0, 0],
                                      "magnitude": -100, "total": True}]})
        cload = self.cards(lines)
        self.assertTrue(all(line.split(",")[1].strip() == "1" for line in cload))
        self.assertTrue(all(line.endswith("-12.5") for line in cload))

    def test_direction_z_keeps_dof_three(self):
        lines = self.emit({"loads": [{"node_set": "SET", "direction": [0, 0, 1],
                                      "magnitude": -80, "total": True}]})
        cload = [line for line in self.cards(lines) if line.split(",")[1].strip() == "3"]
        self.assertEqual(len(cload), 8)
        self.assertTrue(all(line.endswith("-10") for line in cload))

    def test_unnormalised_single_axis_direction_is_normalised(self):
        lines = self.emit({"loads": [{"node_set": "SET", "direction": [0, 0, -5],
                                      "magnitude": 80, "total": True}]})
        cload = self.cards(lines)
        self.assertTrue(all(line.endswith("-10") for line in cload))

    def test_oblique_direction_is_normalised(self):
        lines = self.emit({"loads": [{"node_set": "SET", "direction": [3, 0, -4],
                                      "magnitude": 40, "total": True}]})
        dofs = sorted({line.split(",")[1].strip() for line in self.cards(lines)})
        self.assertEqual(dofs, ["1", "3"])
        ones = [float(line.split(",")[2]) for line in self.cards(lines)
                if line.split(",")[1].strip() == "1"]
        threes = [float(line.split(",")[2]) for line in self.cards(lines)
                  if line.split(",")[1].strip() == "3"]
        self.assertAlmostEqual(sum(ones), 24.0)
        self.assertAlmostEqual(sum(threes), -32.0)
        resultant = (sum(ones) ** 2 + sum(threes) ** 2) ** 0.5
        self.assertAlmostEqual(resultant, 40.0)

    def test_fixed_dof_names_emit_all_three(self):
        lines = self.emit({"boundaries": [{"node_set": "SET",
                                           "dof": ["ux", "uy", "uz"], "value": 0.0}]})
        fixed = self.cards(lines, node=1)
        self.assertEqual(sorted(line.split(",")[1].strip() for line in fixed),
                         ["1", "2", "3"])

    def test_fixed_dof_numbers_emit_all_three(self):
        lines = self.emit({"boundaries": [{"node_set": "SET", "dof": [1, 2, 3]}]})
        fixed = self.cards(lines, node=1)
        self.assertEqual(sorted(line.split(",")[1].strip() for line in fixed),
                         ["1", "2", "3"])

    def test_fixed_unknown_dof_raises(self):
        with self.assertRaises(deck.DeckError):
            self.emit({"boundaries": [{"node_set": "SET", "dof": ["w"]}]})

    def test_all_zero_direction_raises(self):
        with self.assertRaises(deck.DeckError) as caught:
            self.emit({"loads": [{"node_set": "SET", "direction": [0, 0, 0],
                                  "magnitude": 1.0}]})
        self.assertIn("zero", str(caught.exception))
        self.assertIn("SET", str(caught.exception))

    def test_fixed_set_node_print_has_totals(self):
        lines = self.emit({"boundaries": [{"node_set": "SET", "dof": [1, 2, 3]}]})
        self.assertIn("*NODE PRINT, NSET=SET, TOTALS=YES", lines)


if __name__ == "__main__":
    unittest.main()
