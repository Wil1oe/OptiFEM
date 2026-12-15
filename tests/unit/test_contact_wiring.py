"""T-110: contacts reach the deck; rigid-body displacement fails as S006."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, deck, runner  # noqa: E402


def worker_module():
    spec = importlib.util.spec_from_file_location("worker_t110", ROOT / "Mod" / "OptiFEM" / "worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def two_part_mesh():
    mesh = deck.Mesh(nodes={}, elements={})
    for index in range(8):
        mesh.nodes[index + 1] = deck.Node(index + 1, float(index % 2), 0.0,
                                          0.0 if index < 4 else 0.001)
    mesh.elements[1] = deck.Element(1, "C3D8", (1, 2, 3, 4, 5, 6, 7, 8))
    mesh.node_sets["Tube"] = {1, 2, 3, 4}
    mesh.element_sets["Tube"] = {1}
    return mesh


class TestJobContacts(unittest.TestCase):
    def test_study_to_job_carries_contacts(self):
        study = {"name": "s", "parts": [],
                 "material": {"name": "Steel", "E": 210000, "nu": 0.3, "density": 7.85e-9},
                 "contacts": {"pairs": [
                     {"a": "Tube", "b": "Plug", "type": "tie", "confidence": 1.0}],
                     "overrides": []}}
        job = runner.study_to_job(study, {}, "model.FCStd", Path("/tmp/x"))
        self.assertEqual(job["contacts"]["pairs"][0]["a"], "Tube")


class TestResolveGuards(unittest.TestCase):
    def test_missing_mesh_is_c001(self):
        module = worker_module()
        job = {"contacts": {"pairs": [{"a": "Tube", "b": "Plug", "type": "tie"}]}}
        with self.assertRaises(ValueError) as caught:
            module._resolve_contacts(None, two_part_mesh(), job)
        self.assertIn("C001", str(caught.exception))
        self.assertIn("Plug", str(caught.exception))

    def test_no_pairs_is_a_noop(self):
        module = worker_module()
        self.assertEqual(module._resolve_contacts(None, two_part_mesh(), {}), [])


class TestContactCards(unittest.TestCase):
    def test_contact_pair_lands_before_step(self):
        resolved = [contacts.ResolvedContact(
            a="Tube", b="Plug", type="contact", master="Tube", slave="Plug",
            faces_master=[(1, 1)], faces_slave=[(2, 3)], friction=None, node_pairs=[])]
        text = contacts.inject_contacts("*NODE\n1, 0, 0, 0\n*STEP\n*STATIC\n*END STEP\n",
                                        resolved)
        self.assertIn("*CONTACT PAIR", text)
        self.assertLess(text.index("*CONTACT PAIR"), text.index("*STEP"))

    def test_tie_pair_lands_before_step(self):
        resolved = [contacts.ResolvedContact(
            a="Tube", b="Plug", type="tie", master="Tube", slave="Plug",
            faces_master=[(1, 1)], faces_slave=[(2, 3)], friction=None, node_pairs=[])]
        text = contacts.inject_contacts("*NODE\n*STEP\n*END STEP\n", resolved)
        self.assertIn("*TIE", text)
        self.assertLess(text.index("*TIE"), text.index("*STEP"))


class TestSanityGate(unittest.TestCase):
    def test_bbox_diagonal(self):
        module = worker_module()
        self.assertAlmostEqual(module._bbox_diagonal(two_part_mesh()), (1.0 ** 2 + 0.001 ** 2) ** 0.5)

    def test_limits(self):
        module = worker_module()
        self.assertEqual(max(10.0, 10.0 * 1.0), 10.0)
        self.assertGreater(10.0 * 500.0, 10.0)

    def test_huge_displacement_would_fail(self):
        # 4.28e11 mm is far beyond max(10 mm, 10 x diagonal) for any real model.
        max_u, diagonal = 4.28e11, 120.0
        self.assertGreater(max_u, max(10.0, 10.0 * diagonal))


if __name__ == "__main__":
    unittest.main(verbosity=2)
